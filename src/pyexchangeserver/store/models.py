"""The message store: a protocol-agnostic Exchange object model in SQLAlchemy.

Design centre of the whole server. Every access protocol (EAS Sync, EWS
SyncFolderItems/Hierarchy, notifications) is a projection over this model, and
every one of them reduces to *"give me changes in this scope since an opaque
watermark"*. That shapes the load-bearing commitments below, chosen now because
they are the expensive retrofits, and hardened by a
schema review:

1. **Change numbers.** Each mailbox owns a monotonic counter. Every mutation
   (item or folder create/update/delete/move) stamps the affected row's
   ``change_number`` (the sync delta cursor and EWS ChangeKey source). Rows also
   carry a *creation/membership* change number — :attr:`Item.added_to_folder_cn`
   and :attr:`Folder.created_cn` — so a delta scan can classify a hit as new to
   the client (Add/Create) vs modified (Change/Update): the former iff the
   membership CN is itself newer than the client's watermark.
2. **Tombstones.** Deletes and moves-out leave an enumerable tombstone row (by
   ``fid``, no FK — a deleted folder must not orphan-fail its own tombstones).
3. **Stable 64-bit IDs.** Folders and items carry ``fid``/``mid`` from a
   per-mailbox object counter (shared, so a folder and item never collide),
   MAPI-shaped so a future MAPI/HTTP surface needs no migration. Protocol IDs
   derive deterministically and are never re-minted: EAS ``ServerId = str(mid)``,
   ``CollectionId = str(fid)`` (16.1 requires a stable ServerId across resync,
   [MS-ASCMD] 2.2.3.166.8); EWS ``ItemId`` wraps the same, ``ChangeKey`` encodes
   ``change_number``.
4. **Sync epoch.** :attr:`Mailbox.sync_epoch` is embedded in every serialized
   sync token; ``reset-sync`` changes it, so stale tokens are rejected (clean full
   resync) instead of silently going dead. A restore does not: the operator runs
   ``pyexchange-admin reset-sync --all`` after restoring a database.

Objects are typed property bags: common fields are promoted to columns; the rest
live in :class:`ItemProperty`. Email retains its raw MIME blob (deferred-loaded,
never dragged through delta scans); PIM classes use the native-body columns.

Timestamps use :class:`UTCDateTime`: SQLite has no tz, so we store naive UTC and
re-attach ``UTC`` on read — a plain ``DateTime(timezone=True)`` silently drops
offsets and round-trips naive.
"""

from __future__ import annotations

import enum
from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import (
    DDL,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    TypeDecorator,
    UniqueConstraint,
    event,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from . import accessor
from .accessor import Layout, MessageBytes, RequiredMessageBytes
from .blobtriggers import TRIGGERS


def _utcnow() -> datetime:
    return datetime.now(UTC)


class UTCDateTime(TypeDecorator[datetime]):
    """A timezone-aware UTC ``datetime`` stored as naive UTC.

    SQLite drops tzinfo, so a bare ``DateTime(timezone=True)`` corrupts non-UTC
    instants and returns naive values. This normalises to UTC on write and
    re-attaches ``UTC`` on read; naive inputs are rejected rather than guessed.
    """

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: object) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("naive datetime; expected a timezone-aware value")
        return value.astimezone(UTC).replace(tzinfo=None)

    def process_result_value(self, value: datetime | None, dialect: object) -> datetime | None:
        if value is None:
            return None
        return value.replace(tzinfo=UTC)


class Base(DeclarativeBase):
    """Declarative base for all store models."""


# --------------------------------------------------------------------------- #
# Directory / accounts
# --------------------------------------------------------------------------- #


class User(Base):
    """A login principal and its Global Address List (GAL) entry.

    Recipient resolution (EAS ResolveRecipients, EWS ResolveNames) does ANR-style
    prefix matching over the promoted name columns here. Richer per-hit GAL fields
    (phone/title/company/photo/cert) are added additively when GAL search ships.
    """

    __tablename__ = "user"

    id: Mapped[int] = mapped_column(primary_key=True)
    primary_address: Mapped[str] = mapped_column(String(320), unique=True, index=True)
    display_name: Mapped[str] = mapped_column(String(256), default="")
    password_hash: Mapped[str] = mapped_column(String(256), default="")

    # GAL / ANR-searchable attributes
    given_name: Mapped[str] = mapped_column(String(128), default="")
    surname: Mapped[str] = mapped_column(String(128), default="")
    alias: Mapped[str] = mapped_column(String(128), default="", index=True)

    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    #: The web admin role: a role on a real mailbox account, not an identity.
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_utcnow)

    addresses: Mapped[list[UserAddress]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )
    mailbox: Mapped[Mailbox | None] = relationship(
        back_populates="owner", cascade="all, delete-orphan"
    )


class UserAddress(Base):
    """A secondary (alias) SMTP address that routes to a user."""

    __tablename__ = "user_address"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id"), index=True)
    address: Mapped[str] = mapped_column(String(320), unique=True, index=True)

    user: Mapped[User] = relationship(back_populates="addresses")


# --------------------------------------------------------------------------- #
# Mailbox (store root + id/change-number allocators)
# --------------------------------------------------------------------------- #


class Mailbox(Base):
    """A message store: one hierarchy of folders and items for one owner.

    Holds the two monotonic allocators that make the whole sync model work:
    ``next_object_id`` (fids and mids) and ``next_change_number``. Both advance
    atomically (see :mod:`pyexchangeserver.store.ids`) and are correct only while
    every mutation runs in a serialized write transaction (BEGIN IMMEDIATE).
    """

    __tablename__ = "mailbox"

    id: Mapped[int] = mapped_column(primary_key=True)
    owner_user_id: Mapped[int] = mapped_column(ForeignKey("user.id"), unique=True, index=True)

    # Allocators. Start above 0 so 0 stays a reserved/sentinel value.
    next_object_id: Mapped[int] = mapped_column(BigInteger, default=1)
    next_change_number: Mapped[int] = mapped_column(BigInteger, default=1)

    #: Random tag embedded in every sync token. It is rolled by ``reset-sync`` (and by emptying a
    #: mailbox), NOT by a restore: a backup carries its epoch, so the operator runs
    #: ``pyexchange-admin reset-sync --all`` after restoring a database (docs/operations.md 5.3).
    sync_epoch: Mapped[str] = mapped_column(String(32), default=lambda: uuid4().hex)

    #: Mailbox kind: ``"User"`` (a normal person's mailbox) or ``"Room"`` (a
    #: resource mailbox — a bookable room). A Room auto-processes a delivered
    #: meeting invite: the Resource Booking Attendant books the room and replies
    #: ACCEPTED/DECLINED before any human acts ([MS-OXWSMTGS] room resource
    #: auto-accept) — see :func:`pyexchangeserver.meetings.auto_accept_resource`.
    mailbox_type: Mapped[str] = mapped_column(String(16), default="User")

    #: Mailbox-wide meeting-request delivery policy for delegates
    #: ([MS-OXWSDLGM] DeliverMeetingRequestsType; a sibling of the delegate list,
    #: not per-delegate). One of DelegatesOnly / DelegatesAndMe /
    #: DelegatesAndSendInformationToMe / NoForward (the schema enum; DelegatesOnly
    #: is the Exchange default).
    deliver_meeting_requests: Mapped[str] = mapped_column(String(48), default="DelegatesOnly")

    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_utcnow)

    owner: Mapped[User] = relationship(back_populates="mailbox")
    folders: Mapped[list[Folder]] = relationship(
        back_populates="mailbox", cascade="all, delete-orphan"
    )

    @property
    def is_resource(self) -> bool:
        """True for a resource mailbox (a Room) that auto-accepts meeting invites."""
        return self.mailbox_type == "Room"


# --------------------------------------------------------------------------- #
# Folders
# --------------------------------------------------------------------------- #


class Folder(Base):
    """A container of items and subfolders within a mailbox."""

    __tablename__ = "folder"
    __table_args__ = (
        UniqueConstraint("mailbox_id", "fid", name="uq_folder_mailbox_fid"),
        Index("ix_folder_parent", "mailbox_id", "parent_fid"),
        Index("ix_folder_change", "mailbox_id", "change_number"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    mailbox_id: Mapped[int] = mapped_column(ForeignKey("mailbox.id"), index=True)
    #: Stable 64-bit folder id, unique within the mailbox (MAPI FID-shaped).
    fid: Mapped[int] = mapped_column(BigInteger)
    #: Parent folder's fid; NULL only for the mailbox root (``SpecialFolder.MAILBOX_ROOT``).
    parent_fid: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    display_name: Mapped[str] = mapped_column(String(256), default="")
    #: MAPI container class, e.g. IPF.Note / IPF.Appointment ([MS-OXOSFLD]).
    folder_class: Mapped[str] = mapped_column(String(64), default="IPF.Note")
    #: Well-known role (:class:`SpecialFolder` value) or NULL for user folders.
    special_role: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)

    #: Change number at creation — FolderSync emits Add iff this > watermark.
    created_cn: Mapped[int] = mapped_column(BigInteger)
    #: Stamped from the mailbox counter on every folder mutation.
    change_number: Mapped[int] = mapped_column(BigInteger, index=True)

    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_utcnow, onupdate=_utcnow)

    mailbox: Mapped[Mailbox] = relationship(back_populates="folders")
    items: Mapped[list[Item]] = relationship(back_populates="folder", cascade="all, delete-orphan")
    permissions: Mapped[list[FolderPermission]] = relationship(
        back_populates="folder", cascade="all, delete-orphan"
    )


class FolderPermission(Base):
    """A folder ACL entry: one grantee's access-rights role on one folder.

    Deliberately minimal (added for Phase-4 SUT control — the MS-ASCMD suite's
    ``Get/Set-MailboxFolderPermission`` analogues in ``pyexchange-admin``):
    ``grantee`` is either the sentinel ``"default"`` (the folder's Default
    principal — the row Exchange addresses with ``-User Default``) or another
    user's primary SMTP address, lowercased. ``access_rights`` holds a single
    Exchange folder-permission role name (``"None"``, ``"AvailabilityOnly"``,
    ``"Reviewer"``, …; the closed set lives in
    :data:`~pyexchangeserver.store.permissions.ACCESS_RIGHTS_ROLES`).

    Consumed at the EWS authorization chokepoint (Phase 5): `ews/access.py`
    `AccessContext.resolve` reads these rows for cross-mailbox folder access, and
    real GetUserAvailability free/busy (C3) reads the target calendar's
    ``"default"`` row (:func:`~pyexchangeserver.store.permissions.get_folder_permission`)
    and withholds data when it is ``"None"`` ([MS-ASCMD] ResolveRecipients
    availability status 163). Folders with no row have Exchange's implicit
    defaults, applied at read time — see :mod:`.permissions`.
    """

    __tablename__ = "folder_permission"
    __table_args__ = (
        UniqueConstraint("folder_id", "grantee", name="uq_folder_permission_grantee"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    folder_id: Mapped[int] = mapped_column(ForeignKey("folder.id"), index=True)
    #: ``"default"`` or a lowercased primary SMTP address (not FK'd: keeps the
    #: model open to external/anonymous principals, mirroring Exchange).
    grantee: Mapped[str] = mapped_column(String(320))
    access_rights: Mapped[str] = mapped_column(String(32))
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_utcnow, onupdate=_utcnow)

    folder: Mapped[Folder] = relationship(back_populates="permissions")


class DelegateGrant(Base):
    """A delegate relationship: ``grantee_user`` may act on ``grantor_mailbox``.

    The mailbox-level half of [MS-OXWSDLGM] delegation — the *relationship* plus
    the per-delegate flags and the send/impersonate admission bits. Per-folder
    access levels live as ordinary :class:`FolderPermission` rows keyed on the
    delegate's lowercased primary SMTP (written in the same transaction), so this
    table is the authoritative "is user P a delegate of mailbox M, and may they
    send/impersonate" record and the folder ACL refines what P may touch.

    Unlike ``folder_permission.grantee`` (free text — Exchange addresses external
    and ``Default`` principals), ``grantee_user_id`` is a hard FK: a delegate is
    always a provisioned local login that authenticates through
    :func:`pyexchangeserver.eas.auth.authenticate`, and this is the id the
    authorization chokepoint keys on.
    """

    __tablename__ = "delegate_grant"
    __table_args__ = (
        UniqueConstraint("grantor_mailbox_id", "grantee_user_id", name="uq_delegate_grant"),
        Index("ix_delegate_grantee", "grantee_user_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    #: The mailbox being delegated (the grantor's own mailbox).
    grantor_mailbox_id: Mapped[int] = mapped_column(ForeignKey("mailbox.id"), index=True)
    #: The delegate principal — the authorization key.
    grantee_user_id: Mapped[int] = mapped_column(ForeignKey("user.id"), index=True)

    #: [MS-OXWSDLGM] DelegateUser flags.
    view_private_items: Mapped[bool] = mapped_column(Boolean, default=False)
    receive_copies_of_meeting_messages: Mapped[bool] = mapped_column(Boolean, default=False)
    #: Admission bits (not part of the folder ACL): may the delegate send on the
    #: grantor's behalf (From=grantor, Sender=delegate), and may they impersonate
    #: the grantor wholesale via the ExchangeImpersonation header.
    can_send_on_behalf: Mapped[bool] = mapped_column(Boolean, default=True)
    can_impersonate: Mapped[bool] = mapped_column(Boolean, default=False)

    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_utcnow, onupdate=_utcnow)


# --------------------------------------------------------------------------- #
# Items and their children
# --------------------------------------------------------------------------- #


class Item(Base):
    """A Message object: email, appointment, contact, task, or note.

    All item types share this table, discriminated by :attr:`message_class`.
    Common fields are promoted for query/serialisation; the long tail lives in
    :class:`ItemProperty`. Email keeps its raw MIME in :attr:`mime_blob` (the
    authoritative form for email, deferred-loaded); PIM classes use the
    ``native_body_*`` columns as their authoritative body.
    """

    __tablename__ = "item"
    __table_args__ = (
        UniqueConstraint("mailbox_id", "mid", name="uq_item_mailbox_mid"),
        Index("ix_item_folder_change", "folder_id", "change_number"),
        Index("ix_item_mailbox_change", "mailbox_id", "change_number"),
        Index("ix_item_conversation", "mailbox_id", "conversation_id"),
        # Required, not an optimisation: with ``foreign_keys`` on, deleting a blob looks for the
        # rows that refer to it, and without this index that is a scan of every item.
        Index("ix_item_mime_body", "mime_body_id", sqlite_where=text("mime_body_id IS NOT NULL")),
        # The webmail message list, newest first, and its count, answered from the index alone.
        # Not an optimisation to drop: ``body`` (a message's whole text, tens of KB) sits in the
        # row BEFORE ``body_preview`` and ``created_at``, so reading either from the table walks
        # the body's overflow pages -- a folder of 7,000 messages read 300 MB to show 50 rows.
        # Plain columns, all of them the list's (``web.apps.mail.model``): then SQLite knows the
        # index covers the query and takes it over the narrower ones.
        Index(
            "ix_item_list",
            "folder_id",
            "date_received",
            "created_at",
            "mid",
            "mailbox_id",
            "is_associated",
            "message_class",
            "is_read",
            "conversation_id",
            "change_number",
            "subject",
            "body_preview",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    mailbox_id: Mapped[int] = mapped_column(ForeignKey("mailbox.id"), index=True)
    folder_id: Mapped[int] = mapped_column(ForeignKey("folder.id"), index=True)
    #: Stable 64-bit message id, unique within the mailbox (MAPI MID-shaped).
    mid: Mapped[int] = mapped_column(BigInteger)

    #: MAPI message class: IPM.Note, IPM.Appointment, IPM.Contact, IPM.Task,
    #: IPM.StickyNote, IPM.Schedule.Meeting.Request, ...
    message_class: Mapped[str] = mapped_column(String(128), default="IPM.Note", index=True)

    #: Change number when the item entered its current folder (creation or
    #: move-in) — the delta enumerator emits Add iff this > client watermark.
    added_to_folder_cn: Mapped[int] = mapped_column(BigInteger)
    #: Stamped from the mailbox counter on every mutation. This is the ChangeKey
    #: source for EWS and the delta cursor for EAS/EWS sync.
    change_number: Mapped[int] = mapped_column(BigInteger, index=True)
    #: The change number of the last change that was NOT a read-state toggle, as of the last
    #: read-only toggle. Trusted ONLY while ``read_toggle_change_number == change_number`` (see
    #: :func:`~.service.content_change_number_of`): any other writer of ``change_number`` leaves it
    #: stale, and stale is never trusted. EWS SyncFolderItems reads it: a change whose content
    #: number the client's complete floor covers is only a read-flag change
    #: (``t:ReadFlagChange``), the one way macOS Mail learns the read state of a non-message item.
    content_change_number: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    #: The ``change_number`` a read-only toggle took (the marker that makes
    #: ``content_change_number`` valid for exactly that number); NULL for every other row.
    read_toggle_change_number: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    # Promoted common fields.
    subject: Mapped[str] = mapped_column(String(1024), default="")
    is_read: Mapped[bool] = mapped_column(Boolean, default=False)
    #: Associated (hidden/FAI) message — configuration data, not user-visible.
    is_associated: Mapped[bool] = mapped_column(Boolean, default=False)
    size: Mapped[int] = mapped_column(Integer, default=0)
    date_received: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    date_sent: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    internet_message_id: Mapped[str | None] = mapped_column(String(998), nullable=True, index=True)

    # Conversation identity — email2:ConversationId is required in every 14.0+
    # email Sync response ([MS-ASEMAIL]); populated at ingest, never backfilled.
    conversation_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    conversation_index: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)

    # Native body: 1=plain, 2=HTML, 3=RTF, NULL=none ([MS-ASAIRS] NativeBodyType).
    native_body_type: Mapped[int | None] = mapped_column(Integer, nullable=True)
    body: Mapped[str | None] = mapped_column(Text, nullable=True, deferred=True)
    body_preview: Mapped[str | None] = mapped_column(String(255), nullable=True)
    #: Internet code page id for charset round-tripping ([MS-ASEMAIL] InternetCPID).
    internet_cpid: Mapped[int | None] = mapped_column(Integer, nullable=True)

    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_utcnow, onupdate=_utcnow)

    #: Raw RFC 5322 bytes, retained verbatim (email), as the previous release stored them: in this
    #: column, ``mime_blob`` in the database. Release N writes it NULL and reads it only for a row
    #: that is not in the new form (``mime_head`` NULL); the backfill moves it, and release N+1
    #: removes the mapping. Deferred so delta scans never drag the blob through memory.
    mime_blob_legacy: Mapped[bytes | None] = mapped_column(
        "mime_blob", LargeBinary, nullable=True, deferred=True
    )

    # The message in the blob store: the header block through its blank line when
    # that is within 256 KiB (else ``b""``, and the whole message is the body), a reference to the
    # body in ``blob`` (NULL for an empty body), and the exact length of the whole. All three NULL:
    # no message, or one not yet converted, whose bytes are in ``mime_blob_legacy``. The previous
    # release has no such columns.
    mime_head: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True, deferred=True)
    mime_body_id: Mapped[int | None] = mapped_column(ForeignKey("blob.id"), nullable=True)
    mime_len: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    #: The raw RFC 5322 bytes of the message (email), or ``None``: ``bytes`` as ever, over the
    #: columns above (:mod:`pyexchangeserver.store.accessor`). Not a column: a read joins the header
    #: block and the body, an assignment is stored by the session's next flush.
    mime_blob = MessageBytes(
        Layout(
            table="item",
            head="mime_head",
            ref="mime_body_id",
            length="mime_len",
            legacy="mime_blob_legacy",
            legacy_column="mime_blob",
        )
    )

    folder: Mapped[Folder] = relationship(back_populates="items")
    properties: Mapped[list[ItemProperty]] = relationship(
        back_populates="item", cascade="all, delete-orphan"
    )
    recipients: Mapped[list[Recipient]] = relationship(
        back_populates="item", cascade="all, delete-orphan"
    )
    attachments: Mapped[list[Attachment]] = relationship(
        back_populates="item", cascade="all, delete-orphan"
    )


class ItemProperty(Base):
    """One typed MAPI property in an item's property bag.

    Covers both tagged properties (PidTag*) and named properties (a GUID property
    set plus a name or dispid), addressed by EWS ExtendedFieldURI.

    ``prop_key`` identifies the property; the 16-bit property *type* lives only in
    ``prop_type`` and is NOT baked into the key (identity is the 16-bit prop id,
    not the 32-bit tag — [MS-OXWSXPROP]). Canonical forms:
    ``"tag:0x0037"`` (tagged, prop id only) or
    ``"set:{lowercase-guid}/id:0x8005"`` / ``"set:{lowercase-guid}/name:Foo"``.
    """

    __tablename__ = "item_property"
    __table_args__ = (UniqueConstraint("item_id", "prop_key", name="uq_item_property_key"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    item_id: Mapped[int] = mapped_column(ForeignKey("item.id"), index=True)
    #: Canonical, type-free key (see class docstring).
    prop_key: Mapped[str] = mapped_column(String(512))
    #: MAPI property type (PtypString=0x1F, PtypBinary=0x102, ...).
    prop_type: Mapped[int] = mapped_column(Integer)
    value_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    value_blob: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)

    item: Mapped[Item] = relationship(back_populates="properties")


class RecipientType(enum.IntEnum):
    """Recipient roles ([MS-OXOMSG])."""

    ORIG = 0  # From / originator (PidTagSentRepresenting* — the represented owner)
    TO = 1
    CC = 2
    BCC = 3
    #: The actual submitter when Sender != From (send-on-behalf; PidTagSender*).
    #: Distinct from ORIG so a delegated send round-trips both identities.
    SENDER = 4
    #: t:ReplyTo addresses (PidTagReplyRecipientEntries) — where replies go.
    REPLY_TO = 5


class Recipient(Base):
    """An addressee row on an item; also a calendar attendee.

    For a meeting, recipients are its attendees and carry per-attendee state:
    ``attendee_status`` (EAS AttendeeStatus: 0 unknown/2 tentative/3 accept/
    4 decline/5 not-responded) and ``attendee_type`` (1 required/2 optional/
    3 resource).
    """

    __tablename__ = "recipient"
    __table_args__ = (Index("ix_recipient_item", "item_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    item_id: Mapped[int] = mapped_column(ForeignKey("item.id"), index=True)
    recipient_type: Mapped[RecipientType] = mapped_column(Integer)
    email_address: Mapped[str] = mapped_column(String(320), default="")
    display_name: Mapped[str] = mapped_column(String(256), default="")
    routing_type: Mapped[str] = mapped_column(String(16), default="SMTP")
    attendee_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    attendee_type: Mapped[int | None] = mapped_column(Integer, nullable=True)

    item: Mapped[Item] = relationship(back_populates="recipients")


class AttachMethod(enum.IntEnum):
    """Attachment storage method ([MS-OXCMSG] PidTagAttachMethod subset).

    v1 stores all attachments — including ``message/rfc822`` parts — by value.
    First-class embedded-message Items (EWS ItemAttachment) are deferred until a
    client demands them, avoiding a nullable ``folder_id`` on :class:`Item`.
    """

    BY_VALUE = 1  # bytes in Attachment.content


class Attachment(Base):
    """A file (or by-value message) attachment on an item."""

    __tablename__ = "attachment"
    __table_args__ = (
        UniqueConstraint("item_id", "attach_number", name="uq_attachment_item_number"),
        Index("ix_attachment_item", "item_id"),
        Index("ix_attachment_blob", "blob_id", sqlite_where=text("blob_id IS NOT NULL")),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    item_id: Mapped[int] = mapped_column(ForeignKey("item.id"), index=True)
    #: Ordinal within the item, allocated max+1 and never reused; the durable
    #: handle behind the derived EWS AttachmentId / EAS FileReference.
    attach_number: Mapped[int] = mapped_column(Integer, default=0)
    method: Mapped[AttachMethod] = mapped_column(Integer, default=AttachMethod.BY_VALUE)
    name: Mapped[str] = mapped_column(String(512), default="")
    content_type: Mapped[str] = mapped_column(String(256), default="application/octet-stream")
    content_id: Mapped[str | None] = mapped_column(String(256), nullable=True)
    #: The URI locating the attachment content on the Web (t:ContentLocation,
    #: [MS-OXWSATT] §2.2.4.6); set by CreateAttachment, absent for delivered MIME.
    content_location: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    is_inline: Mapped[bool] = mapped_column(Boolean, default=False)
    size: Mapped[int] = mapped_column(Integer, default=0)
    #: The file's decoded bytes as the previous release stored them: in this column, ``content`` in
    #: the database (see :attr:`Item.mime_blob_legacy`).
    content_legacy: Mapped[bytes | None] = mapped_column(
        "content", LargeBinary, nullable=True, deferred=True
    )
    #: The file in the blob store. NULL: no content, or a row not yet converted,
    #: whose bytes are in ``content_legacy``. An empty file is a reference to the one empty blob,
    #: never NULL (see ``blobstore``).
    blob_id: Mapped[int | None] = mapped_column(ForeignKey("blob.id"), nullable=True)

    #: The file's bytes, or ``None``: ``bytes`` as ever, over ``blob_id`` (see
    #: :attr:`Item.mime_blob`). A row's file is loaded by reading this and by nothing else.
    content = MessageBytes(
        Layout(
            table="attachment",
            ref="blob_id",
            legacy="content_legacy",
            legacy_column="content",
        )
    )

    item: Mapped[Item] = relationship(back_populates="attachments")


# --------------------------------------------------------------------------- #
# Tombstones (enumerable deletes for sync)
# --------------------------------------------------------------------------- #


class ItemTombstone(Base):
    """Records an item removed from (or moved out of) a folder.

    A folder-scoped sync reports these as deletions when their change number is
    newer than the client's watermark. A move writes a tombstone in the source
    folder while the live item moves to the destination. The folder is referenced
    by ``folder_fid`` (no FK) so deleting the folder never orphan-fails its own
    tombstones.
    """

    __tablename__ = "item_tombstone"
    __table_args__ = (
        Index("ix_item_tombstone_folder_change", "mailbox_id", "folder_fid", "change_number"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    mailbox_id: Mapped[int] = mapped_column(ForeignKey("mailbox.id"), index=True)
    folder_fid: Mapped[int] = mapped_column(BigInteger)
    mid: Mapped[int] = mapped_column(BigInteger)
    #: Copied from the item at delete/move-out, so a normal-scope sync does not
    #: surface deletes of associated (FAI) items (and vice versa).
    is_associated: Mapped[bool] = mapped_column(Boolean, default=False)
    change_number: Mapped[int] = mapped_column(BigInteger, index=True)
    deleted_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_utcnow)


class FolderTombstone(Base):
    """Records a folder removed from a mailbox's hierarchy."""

    __tablename__ = "folder_tombstone"
    __table_args__ = (Index("ix_folder_tombstone_mailbox_change", "mailbox_id", "change_number"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    mailbox_id: Mapped[int] = mapped_column(ForeignKey("mailbox.id"), index=True)
    fid: Mapped[int] = mapped_column(BigInteger)
    change_number: Mapped[int] = mapped_column(BigInteger, index=True)
    deleted_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_utcnow)


# --------------------------------------------------------------------------- #
# Device partnerships and per-collection sync state (EAS/EWS)
# --------------------------------------------------------------------------- #


class Device(Base):
    """A client device partnership (primarily EAS; also EWS notification hosts).

    §3.1.5.9 duplicate detection for client Adds lives in :class:`SyncClientAdd`
    (per device+collection+ClientId → the original ServerId). The
    whole-request/response cache is the unused remainder: the EAS Sync unit is
    one multi-collection document with request-global elements (Wait, global
    WindowSize, Partial), so empty-request replay would cache it per device —
    ``last_sync_request``/``last_sync_response`` stay deliberately unused
    (full-replay cache is out of scope).
    """

    __tablename__ = "device"
    __table_args__ = (UniqueConstraint("user_id", "device_id", name="uq_device_user_device"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id"), index=True)
    device_id: Mapped[str] = mapped_column(String(64))
    device_type: Mapped[str] = mapped_column(String(64), default="")
    protocol_version: Mapped[str] = mapped_column(String(8), default="")
    policy_key: Mapped[str | None] = mapped_column(String(32), nullable=True)
    #: DeviceInformation (model/OS/etc.), stored as JSON text.
    device_info: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: EAS Ping parameters between requests, stored as JSON text.
    ping_state: Mapped[str | None] = mapped_column(Text, nullable=True)

    #: Whole previous Sync request/response, for empty-request replay and
    #: idempotent duplicate-request re-send ([MS-ASCMD] 2.2.1.21.1, 3.1.5.9).
    last_sync_request: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    last_sync_response: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)

    first_sync_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_utcnow, onupdate=_utcnow)

    sync_states: Mapped[list[SyncState]] = relationship(
        back_populates="device", cascade="all, delete-orphan"
    )
    client_adds: Mapped[list[SyncClientAdd]] = relationship(
        back_populates="device", cascade="all, delete-orphan"
    )


class SyncState(Base):
    """Per-(device, collection) synchronisation state.

    ``collection_key`` is a folder ``fid`` as text, or the sentinel
    ``"hierarchy"`` for the folder-hierarchy chain. Keeps the current and previous
    sync keys *and their watermarks*, so the previous key can be honoured (delta
    recomputed from ``prev_watermark``) even when the cached response no longer
    applies — instead of forcing a full resync.
    """

    __tablename__ = "sync_state"
    __table_args__ = (
        UniqueConstraint("device_id", "collection_key", name="uq_sync_device_collection"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    device_id: Mapped[int] = mapped_column(ForeignKey("device.id"), index=True)
    collection_key: Mapped[str] = mapped_column(String(64))

    sync_key: Mapped[str] = mapped_column(String(64), default="0")
    prev_sync_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    #: Change-number high-water mark for the current sync_key.
    watermark: Mapped[int] = mapped_column(BigInteger, default=0)
    #: Change-number high-water mark for prev_sync_key (rotated in lockstep).
    prev_watermark: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    #: JSON list of the airsync:Supported child tags from the initial (priming)
    #: Sync, or NULL when none was sent. Drives Change ghosting ([MS-ASCMD]
    #: 2.2.3.184 rules R5906/R5907): NULL = nothing ghosted, [] = every
    #: ghostable element ghosted, [tags] = exactly those tags not ghosted.
    supported_tags: Mapped[str | None] = mapped_column(Text, nullable=True)

    #: Per-collection FilterType / sync-window cache, JSON (the schema
    #: is designed once in ``eas/commands/base.py``):
    #: ``{"filter_type": <int>, "window_start": <compact UTC>|absent,
    #: "prev_window_start": <compact UTC>|absent, "unread": [<mid>]|absent}``.
    #: ``filter_type`` is the cached [MS-ASCMD] 2.2.3.64.2 FilterType; the rest is
    #: the SoftDelete boundary engine's. BodyPreference/MIMESupport
    #: caching is deliberately NOT here; Supported ghosting lives in its
    #: own ``supported_tags`` column above.
    cached_options: Mapped[str | None] = mapped_column(Text, nullable=True)

    #: Whether :class:`SyncHeld` records what this collection's device holds (see
    #: ``eas/held.py``). False on a row that predates the table: its first Sync seeds the set.
    held_tracked: Mapped[bool] = mapped_column(default=False, server_default="0")
    #: The SyncKey the held rows were last written for (``eas/held.py``): the key whose response
    #: they are pending on, or the key a re-seed reconstructed them at. The record is trusted only
    #: while it names the CURRENT ``sync_key``; code that advances the key without writing the
    #: record (an older release, after a rollback) leaves it behind, and the next Sync re-seeds.
    held_key: Mapped[str | None] = mapped_column(String(64), nullable=True)

    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_utcnow, onupdate=_utcnow)

    device: Mapped[Device] = relationship(back_populates="sync_states")
    held: Mapped[list[SyncHeld]] = relationship(
        back_populates="state", cascade="all, delete-orphan", passive_deletes=True
    )


class SyncHeld(Base):
    """One item a device holds in one collection (the server-side twin of the device's local
    copy), kept so Sync can tell Add from Change and SoftDelete from nothing exactly, as
    Exchange's sync state does, instead of inferring it from the watermark.

    A row follows the client's acknowledgement of the SyncKey the server minted: ``added_key`` /
    ``removed_key`` name the key whose response added / removed the item and stay set until the
    client presents that key (committed) or the key before it (the response was lost: rolled
    back), exactly as ``prev_sync_key`` / ``prev_watermark`` rotate. Both NULL = committed.
    """

    __tablename__ = "sync_held"

    sync_state_id: Mapped[int] = mapped_column(
        ForeignKey("sync_state.id", ondelete="CASCADE"), primary_key=True
    )
    mid: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    added_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    removed_key: Mapped[str | None] = mapped_column(String(64), nullable=True)

    state: Mapped[SyncState] = relationship(back_populates="held")


class SyncClientAdd(Base):
    """A Sync Add's ClientId -> ServerId mapping — the [MS-ASCMD] 3.1.5.9
    duplicate-detection record for the Add path.

    A retransmitted Sync Add re-presents the same (device, collection, ClientId)
    triple; the unique constraint arbitrates concurrent retransmits and the
    stored ``server_mid`` is re-served as the ServerId. ``server_mid`` is
    deliberately NOT a foreign key to ``item``: the mapping must outlive the
    item so a replay after a delete still answers the original ServerId (the
    client converges via the delta's Delete). Rows older than 7 days are purged
    opportunistically by the next Add-carrying Sync request.
    """

    __tablename__ = "sync_client_add"
    __table_args__ = (
        UniqueConstraint(
            "device_id",
            "collection_key",
            "client_id",
            name="uq_clientadd_device_collection_client",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    device_id: Mapped[int] = mapped_column(ForeignKey("device.id"), index=True)
    #: The folder ``fid`` as text (the SyncState convention).
    collection_key: Mapped[str] = mapped_column(String(64))
    #: The airsync:ClientId presented by the Add (the OutboundMessage width).
    client_id: Mapped[str] = mapped_column(String(64))
    #: The item mid answered as ServerId (not an FK — see the class docstring).
    server_mid: Mapped[int]
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_utcnow)

    device: Mapped[Device] = relationship(back_populates="client_adds")


# --------------------------------------------------------------------------- #
# Notification subscriptions (EWS pull/streaming — MS-OXWSNTIF)
# --------------------------------------------------------------------------- #


class NotificationSubscription(Base):
    """A client's live notification subscription over a set of folders.

    Backs EWS pull/streaming notifications ([MS-OXWSNTIF]). The *events* a
    subscription reports are never stored here — they are derived on demand from
    the same change-number-stamped item/folder rows and tombstones the sync
    delta engine reads (:mod:`.notifications`). Only the durable subscription
    identity lives in this row: which folders it watches, which event types it
    wants, and the change-number watermark it has drained up to.
    """

    __tablename__ = "notification_subscription"
    __table_args__ = (
        UniqueConstraint("subscription_id", name="uq_notification_subscription_id"),
        Index("ix_notification_subscription_mailbox", "mailbox_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    mailbox_id: Mapped[int] = mapped_column(ForeignKey("mailbox.id"))
    #: Opaque server-chosen id echoed by GetEvents/Unsubscribe/GetStreamingEvents.
    subscription_id: Mapped[str] = mapped_column(String(64))
    #: "Pull" or "Streaming" (push notifications are not implemented).
    kind: Mapped[str] = mapped_column(String(16), default="Pull")
    #: True when the subscription watches every folder (SubscribeToAllFolders);
    #: then ``folder_fids`` is ignored.
    all_folders: Mapped[bool] = mapped_column(Boolean, default=False)
    #: JSON array of watched folder fids (ignored when ``all_folders``).
    folder_fids: Mapped[str] = mapped_column(Text, default="[]")
    #: JSON array of subscribed event-type names (CreatedEvent, NewMailEvent, ...).
    event_types: Mapped[str] = mapped_column(Text, default="[]")
    #: Change-number high-water mark this subscription has been drained up to.
    watermark: Mapped[int] = mapped_column(BigInteger, default=0)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_utcnow)
    #: The last time a client used the subscription (Subscribe, GetEvents, and a
    #: GetStreamingEvents connect / delivery / disconnect). Drives pruning
    #: (:func:`~pyexchangeserver.store.notifications.prune_subscriptions`); NULL is
    #: read as ``created_at`` (the migration backfills existing rows to it).
    last_activity_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    #: A Pull subscription's requested ``Timeout`` in minutes — how long it may sit
    #: idle without a GetEvents ([MS-OXWSNTIF] §3.1.4.3.3.5 / §3.1.4.3.4.2, 1..1440).
    #: NULL when absent from the request (and for every pre-existing row);
    #: Streaming subscriptions carry no ``Timeout`` and leave it NULL.
    timeout_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)


# --------------------------------------------------------------------------- #
# Server-side inbox rules (EWS GetInboxRules/UpdateInboxRules — MS-OXWSRULES;
# delivery-time evaluation — MS-OXORULE)
# --------------------------------------------------------------------------- #


class InboxRule(Base):
    """One server-side inbox rule: EWS-visible fields plus the engine's inputs.

    The EWS ops (GetInboxRules/UpdateInboxRules, [MS-OXWSRULES]) round-trip this
    row; the delivery-time engine ([MS-OXORULE]) evaluates enabled rows against
    each primary Inbox delivery in ``(priority ASC, id ASC)`` order (duplicate
    priorities are permitted, so the tuple keeps evaluation deterministic).

    ``rule_id`` is a server-minted opaque token (``uuid4().hex``), minted on
    CreateRuleOperation and immutable across SetRuleOperation. ``priority`` is
    both the EWS Priority and the engine's PidTagRuleSequence evaluation order —
    one column. ``conditions_json`` is a JSON envelope
    ``{"predicate": "<AQS query string>", "conditions_xml": "...",
    "exceptions_xml": "..."}``: the predicate is a plain AQS query *string*
    recompiled at evaluation time (lambda-bearing Node trees are never
    serialized); the verbatim sub-XML preserves byte fidelity for the Get
    round-trip. ``actions_json`` is the executor's action list, stored in
    client-sent order for Get round-trip fidelity.
    """

    __tablename__ = "inbox_rule"
    __table_args__ = (UniqueConstraint("mailbox_id", "rule_id", name="uq_inbox_rule_mailbox_rid"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    mailbox_id: Mapped[int] = mapped_column(ForeignKey("mailbox.id"), index=True)
    #: Server-minted opaque token (``uuid4().hex``); stable across Set, the key
    #: Set/Delete operations reference.
    rule_id: Mapped[str] = mapped_column(String(64))
    display_name: Mapped[str] = mapped_column(Text, default="")
    #: EWS Priority AND the engine's evaluation order (PidTagRuleSequence).
    priority: Mapped[int] = mapped_column(Integer, default=0)
    is_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    #: StopProcessingRules — a match on this rule halts evaluation of later rules.
    is_stop: Mapped[bool] = mapped_column(Boolean, default=False)
    #: JSON envelope {"predicate", "conditions_xml", "exceptions_xml"} (see class docstring).
    conditions_json: Mapped[str] = mapped_column(Text, default="{}")
    #: JSON action list in client-sent order, e.g.
    #: [{"move": fid} | {"copy": fid} | {"markRead": true} | {"categorize": [names]}
    #:  | {"delete": true} | {"stop": true} | {"forward": [addr, ...]}
    #:  | {"forwardAsAttachment": [addr, ...]} | {"redirect": [addr, ...]}
    #:  | {"replyWithMessage": <itemId>}].
    actions_json: Mapped[str] = mapped_column(Text, default="[]")
    #: When the rule last gained, changed or was turned on with an action that sends mail (set by
    #: :func:`pyexchangeserver.rules.changes.notify`, shown on the admin's Forwarding page);
    #: ``None`` for a rule that has not been touched since this column existed.
    sending_since: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    #: A rule that sends mail, written over EWS (which asks only for the password) for an account
    #: with two-step on, is stored OFF with this flag until the owner confirms it in webmail with
    #: password and code (:mod:`pyexchangeserver.rules.changes`). EWS shows it as disabled.
    awaiting_confirmation: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("0")
    )


# --------------------------------------------------------------------------- #
# Outbound submission queue and Out-of-Office
# --------------------------------------------------------------------------- #


class OutboundState(enum.StrEnum):
    QUEUED = "queued"
    SENDING = "sending"
    SENT = "sent"
    FAILED = "failed"
    #: A rule's forward, redirect or reply that a delivery recorded in its own transaction and that
    #: nobody has composed yet: the row holds no message
    #: (``mime_blob`` is ``b""``, ``envelope_to`` is ``[]``) and ``compose_spec`` says what to
    #: compose. The relay's query is ``state == QUEUED``, so it never sees such a row: whoever
    #: composes it (:mod:`pyexchangeserver.pendingsend`) fills it and moves it to QUEUED, or to
    #: SENT when every recipient was local, or to FAILED.
    COMPOSING = "composing"
    #: A message held until its time (:mod:`pyexchangeserver.scheduledsend`): ``next_attempt_at`` is
    #: the time it is to go out (UTC), ``compose_spec`` names the Outbox item that is the message,
    #: and the row holds no message of its own. The relay's query is ``state = 'queued'``, so it
    #: never sees one; the relay's pass releases the due ones (the send is made by
    #: ``scheduledsend.release_steps``), which end ``sent``, or ``failed`` with the reason.
    SCHEDULED = "scheduled"


class OutboundMessage(Base):
    """A message accepted from a client (EAS SendMail / EWS SendItem) or SMTP submission, awaiting
    relay. Persisted, so that neither a crash nor a power cut loses accepted mail (a commit is on
    the disk when it returns: ``SYNCHRONOUS`` in :mod:`.database`).

    The row doubles as the send-dedupe record, and it is made for every send, one to local
    recipients only as well (state SENT, no message): a retried EAS send carrying a seen
    ``client_id`` gets Status 118 MessagePreviouslySent rather than a re-send, and a send whose
    client gave no id is known by ``internet_message_id`` and ``send_digest``
    (:mod:`pyexchangeserver.smtp.sendkey`). A settled row is never deleted.
    """

    __tablename__ = "outbound_message"
    __table_args__ = (
        UniqueConstraint("device_id", "client_id", name="uq_outbound_device_client"),
        Index("ix_outbound_state_next", "state", "next_attempt_at"),
        Index("ix_outbound_body", "body_id", sqlite_where=text("body_id IS NOT NULL")),
        # The look-up of a retry (:func:`~pyexchangeserver.smtp.sendkey.previous_send`): by the
        # mailbox and the Message-ID the client wrote. Partial, so that the rows that have no key
        # (a ClientId's, a rule's, a meeting's, a message that had no Message-ID) are not in it.
        Index(
            "ix_outbound_send_key",
            "mailbox_id",
            "internet_message_id",
            sqlite_where=text("internet_message_id IS NOT NULL"),
        ),
        # The hourly count of a mailbox's rule sends (:func:`~pyexchangeserver.rules.safeguards
        # .sent_this_hour`): its rows of the last hour, at every delivery a rule sends from.
        Index("ix_outbound_mailbox_created", "mailbox_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    mailbox_id: Mapped[int | None] = mapped_column(ForeignKey("mailbox.id"), nullable=True)
    #: EAS SendMail ClientId (dedupe token); NULL for SMTP-submitted mail.
    client_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    device_id: Mapped[int | None] = mapped_column(ForeignKey("device.id"), nullable=True)

    envelope_from: Mapped[str] = mapped_column(String(320))
    #: JSON array of RCPT TO addresses. (A ``composing`` row has ``[]``, until a meeting message's
    #: fill has stored a copy: then the copies it has stored so far, ``"#sent"`` and the lower-cased
    #: addresses of the local attendees -- :func:`pyexchangeserver.meetings.fill_recorded_invite`.)
    envelope_to: Mapped[str] = mapped_column(Text)

    state: Mapped[OutboundState] = mapped_column(String(16), default=OutboundState.QUEUED)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: Per-recipient delivery status, a JSON object mapping each envelope_to
    #: address to ``{"state": "pending"|"sent"|"failed", "code": <int|null>,
    #: "diag": <str|null>}``. NULL means "not yet attempted" (a legacy row or a
    #: freshly-queued message) — the relay then treats every ``envelope_to``
    #: address as pending. This is what lets the relay retry only the still-
    #: pending recipients, mark the row SENT only when none remain pending, and
    #: bounce ONLY the permanently-failed recipients (multi-domain multi-recipient
    #: sends are no longer all-or-nothing).
    recipient_status: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: What a ``composing`` row is to compose, a JSON object (:class:`pyexchangeserver.pendingsend.
    #: ComposeSpec`): the action, the resolved recipients, the source item's id, the SRS envelope
    #: sender of a redirect, the template item of a reply. NULL on every row that no rule
    #: recorded; kept on the row once it is composed, as the record of where the send came from.
    #: The previous release has no such column and ignores it.
    compose_spec: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: The Message-ID the client wrote in the message of a send whose client gave no id (no
    #: ClientId: Mac Mail's CreateItem, an SMTP client of the MSA), as it wrote it, and
    #: ``send_digest``, the hex SHA-256 of the message as it sent it and of the people it went to
    #: (:class:`~pyexchangeserver.smtp.sendkey.SendKey`). Together they say that a second copy of
    #: the message is the same send. NULL on every other row, and on every row the previous release
    #: wrote (it never recorded a key, so a retry across a rollback is a send of its own).
    internet_message_id: Mapped[str | None] = mapped_column(String(998), nullable=True)
    send_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_utcnow)

    #: The message as the previous release stored it: in this column, ``mime_blob`` in the database
    #: (see :attr:`Item.mime_blob_legacy`). NOT NULL, so a row in the new form holds ``b""`` here.
    mime_blob_legacy: Mapped[bytes] = mapped_column("mime_blob", LargeBinary, deferred=True)

    #: The message in the blob store, as on :class:`Item`. All three NULL: a row
    #: not yet converted, whose message is in ``mime_blob_legacy``. A settled or ``composing`` row
    #: in the new form has ``mime_head`` ``b""``, no body and ``mime_len`` 0.
    mime_head: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True, deferred=True)
    body_id: Mapped[int | None] = mapped_column(ForeignKey("blob.id"), nullable=True)
    mime_len: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    #: The message to relay, or ``b""`` once it is settled: ``bytes`` as ever, over the columns
    #: above (see :attr:`Item.mime_blob`).
    mime_blob = RequiredMessageBytes(
        Layout(
            table="outbound_message",
            head="mime_head",
            ref="body_id",
            length="mime_len",
            legacy="mime_blob_legacy",
            legacy_column="mime_blob",
            empty_legacy=b"",
        )
    )


class OofState(enum.StrEnum):
    DISABLED = "disabled"
    ENABLED = "enabled"
    SCHEDULED = "scheduled"


class OofSettings(Base):
    """Out-of-Office configuration for a user, shared by EAS Settings/Oof and EWS
    Get/SetUserOofSettings. The reply-once send-log is :class:`OofReplyLog`
    below; :attr:`activation_id` scopes it per enable cycle.
    """

    __tablename__ = "oof_settings"

    user_id: Mapped[int] = mapped_column(ForeignKey("user.id"), primary_key=True)
    state: Mapped[OofState] = mapped_column(String(16), default=OofState.DISABLED)
    start_utc: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    end_utc: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    internal_reply: Mapped[str] = mapped_column(Text, default="")
    external_reply: Mapped[str] = mapped_column(Text, default="")
    #: "none" | "known" | "all" — who external replies go to. Doubles as the
    #: EAS per-external-audience Enabled flags: known = not "none", unknown =
    #: "all" (Exchange cannot enable the unknown audience without the known one).
    external_audience: Mapped[str] = mapped_column(String(8), default="all")
    #: Whether the internal audience gets a reply while OOF is on. EWS has no
    #: internal toggle (internal replies always send), hence the True default;
    #: EAS Settings/Oof can switch it off per [MS-ASCMD] Enabled.
    internal_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    #: "TEXT" | "HTML" — format the stored replies were written in.
    internal_body_type: Mapped[str] = mapped_column(String(4), default="TEXT")
    external_body_type: Mapped[str] = mapped_column(String(4), default="TEXT")
    #: Monotonic id bumped each time OOF is (re)enabled; scopes the reply-once log.
    activation_id: Mapped[int] = mapped_column(Integer, default=0)


class OofReplyLog(Base):
    """Reply-once ledger for the OOF auto-reply engine (:mod:`.oof`).

    One row per (user, activation cycle, sender address): its presence means
    the user has already auto-replied to that sender during the current OOF
    activation, so the engine skips further replies [MS-OXWOOF]. Bumping
    :attr:`OofSettings.activation_id` on every re-enable (toggling OOF off then
    on) scopes the ledger to a single enable cycle, and the housekeeping purge
    of ``activation_id <`` rows keeps it bounded.
    """

    __tablename__ = "oof_reply_log"
    __table_args__ = (
        UniqueConstraint("user_id", "activation_id", "sender", name="uq_oof_reply_log"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id"), index=True)
    #: The :attr:`OofSettings.activation_id` in force when this reply was sent.
    activation_id: Mapped[int] = mapped_column(Integer)
    #: Sender address the reply went to, stored lowercased (header-From reality;
    #: aliases of a local sender each draw their own reply — see :mod:`.oof`).
    sender: Mapped[str] = mapped_column(String(320))
    sent_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_utcnow)


# --------------------------------------------------------------------------- #
# Web UI (src/pyexchangeserver/web): sessions, pending sign-ins, preferences, two-step
# --------------------------------------------------------------------------- #


class WebSession(Base):
    """A signed-in browser of the web UI.

    The browser's cookie holds 32 random bytes; only their SHA-256 (:attr:`id_hash`, hex) is
    stored, so a copy of the database cannot be replayed as a cookie. ``pw_fp`` is the first 16
    bytes (hex) of the SHA-256 of ``user.password_hash`` at sign-in: when the password changes
    the fingerprint no longer matches and the session ends, with no change to the admin CLI.
    """

    __tablename__ = "web_session"

    id_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id", ondelete="CASCADE"), index=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_utcnow)
    #: The absolute end of the session (sign-in + 30 days).
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime, index=True)
    #: "Keep me signed in": the idle limit is the absolute one instead of 12 hours.
    keep: Mapped[bool] = mapped_column(Boolean, default=False)
    #: 32 random bytes (hex) the session's CSRF token is derived from.
    csrf_secret: Mapped[str] = mapped_column(String(64))
    pw_fp: Mapped[str] = mapped_column(String(32))
    user_agent: Mapped[str] = mapped_column(String(200), default="")
    ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    #: The admin elevation's idle end (sliding), its absolute end, and the step-up
    #: ("sudo") window. ``NULL`` = not elevated / no step-up.
    admin_until: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    admin_absolute_until: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    sudo_until: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)


class WebPending(Base):
    """A password-verified web sign-in waiting for its second step.

    Single use, five minutes. ``next`` is where the sign-in goes afterwards (already checked
    to be a local path); ``attempts`` counts wrong codes.
    """

    __tablename__ = "web_pending"

    id_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id", ondelete="CASCADE"), index=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_utcnow)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime, index=True)
    keep: Mapped[bool] = mapped_column(Boolean, default=False)
    next: Mapped[str | None] = mapped_column(String(512), nullable=True)
    ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    #: The password step's fingerprint, as ``web_session.pw_fp``: the code step refuses a pending
    #: sign-in whose password has changed since. ``NULL`` only on a row made before this column.
    pw_fp: Mapped[str | None] = mapped_column(String(32), nullable=True)


class WebPref(Base):
    """One per-user web UI preference (a key and a text value; the web alone reads it)."""

    __tablename__ = "web_pref"

    user_id: Mapped[int] = mapped_column(
        ForeignKey("user.id", ondelete="CASCADE"), primary_key=True
    )
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_utcnow, onupdate=_utcnow)


class TrustedForwarder(Base):
    """An external address a user forwards their own mail from (``smtp.forwarders``): mail whose
    envelope sender is this address and whose provider vouched for its DMARC pass goes to this
    user's Inbox instead of Junk. ``address`` is :func:`~pyexchangeserver.mailaddr.fold_address`."""

    __tablename__ = "trusted_forwarder"
    __table_args__ = (UniqueConstraint("user_id", "address", name="uq_trusted_forwarder"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id", ondelete="CASCADE"), index=True)
    address: Mapped[str] = mapped_column(String(320))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_utcnow)


class WebTotp(Base):
    """A user's two-step sign-in for the web. Its presence requires app passwords on devices.

    ``last_used_step`` makes a code single use; ``recovery_hashes`` is a JSON list of SHA-256
    hex digests; the ``fail_*`` / ``locked_until`` / ``lock_level`` columns are the per-user
    guessing budget.
    """

    __tablename__ = "web_totp"

    user_id: Mapped[int] = mapped_column(
        ForeignKey("user.id", ondelete="CASCADE"), primary_key=True
    )
    secret: Mapped[str] = mapped_column(String(128))
    enabled_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_utcnow)
    last_used_step: Mapped[int] = mapped_column(BigInteger, default=0)
    recovery_hashes: Mapped[str] = mapped_column(Text, default="[]")
    fail_count: Mapped[int] = mapped_column(Integer, default=0)
    fail_window_start: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    locked_until: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    lock_level: Mapped[int] = mapped_column(Integer, default=0)


class AppPassword(Base):
    """A revocable device credential bound to one enrollment in two-step sign-in."""

    __tablename__ = "app_password"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=lambda: uuid4().hex)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("web_totp.user_id", ondelete="CASCADE"), index=True
    )
    label: Mapped[str] = mapped_column(String(64))
    digest: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_utcnow)


# --------------------------------------------------------------------------- #
# The web admin panel
# --------------------------------------------------------------------------- #


class ServerSetting(Base):
    """One admin-editable setting, the database under the env file.

    ``key`` is the env name without ``PYEXCHANGE_``. The env file wins over a row.
    """

    __tablename__ = "server_setting"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")
    is_secret: Mapped[bool] = mapped_column(Boolean, default=False)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_utcnow)
    updated_by: Mapped[str] = mapped_column(String(320), default="")


class MailDomain(Base):
    """A domain this server handles and its DKIM state."""

    __tablename__ = "mail_domain"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(253), unique=True)
    selector: Mapped[str] = mapped_column(String(63), default="")
    key_path: Mapped[str] = mapped_column(String(512), default="")
    next_selector: Mapped[str] = mapped_column(String(63), default="")
    next_key_path: Mapped[str] = mapped_column(String(512), default="")
    is_primary: Mapped[bool] = mapped_column(Boolean, default=False)
    mail_host: Mapped[str] = mapped_column(String(253), default="")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_utcnow)
    checks_json: Mapped[str] = mapped_column(Text, default="")
    checks_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    #: The admin's switch "allow forwarding to outside addresses" for the mailboxes of this domain:
    #: when off, a rule's forward or redirect to an address this server does not host is refused at
    #: write time and skipped at delivery (:mod:`pyexchangeserver.rules.safeguards`). On by default.
    allow_outside_forwarding: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=text("1")
    )


class AdminAudit(Base):
    """One row of the admin audit log: a SHA-256 hash chain.

    Never holds a password, code, secret or key.
    """

    __tablename__ = "admin_audit"

    id: Mapped[int] = mapped_column(primary_key=True)
    at: Mapped[datetime] = mapped_column(UTCDateTime, default=_utcnow, index=True)
    actor_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    actor: Mapped[str] = mapped_column(String(320), default="")
    ip: Mapped[str] = mapped_column(String(64), default="")
    action: Mapped[str] = mapped_column(String(64), index=True)
    target: Mapped[str] = mapped_column(String(320), default="")
    detail: Mapped[str] = mapped_column(Text, default="{}")
    prev_hash: Mapped[str] = mapped_column(String(64), default="")
    hash: Mapped[str] = mapped_column(String(64), default="")


class MailProbe(Base):
    """An inbound test mail address, open for 30 minutes. No message is kept."""

    __tablename__ = "mail_probe"

    id: Mapped[int] = mapped_column(primary_key=True)
    domain_id: Mapped[int] = mapped_column(
        ForeignKey("mail_domain.id", ondelete="CASCADE"), index=True
    )
    address: Mapped[str] = mapped_column(String(320), unique=True)
    created_by: Mapped[str] = mapped_column(String(320), default="")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_utcnow)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime, index=True)
    received_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    result_json: Mapped[str] = mapped_column(Text, default="")


# --------------------------------------------------------------------------- #
# The blob store
# --------------------------------------------------------------------------- #
#
# Every message body (the bytes after the header block) and every attachment's content is stored
# once, whoever refers to it: a row of ``blob`` (its SHA-256, its size, how many rows refer to it)
# and one write-once row of ``blob_data`` (the bytes). ``item``, ``attachment`` and
# ``outbound_message`` hold only references. These two classes exist for the schema (``create_all``,
# Alembic) and for the audit; no relationship loads a blob's bytes, and the rows are written and
# read by ``store/blobstore.py`` alone (a test fails when another module names ``blob_data``).


class Blob(Base):
    """One distinct byte string: its SHA-256, its size, and how many rows refer to it.

    Small, and UPDATEd by the triggers of :mod:`pyexchangeserver.store.blobtriggers` whenever a
    reference is taken or dropped, which is why the count is here and not beside the bytes: an
    UPDATE of a row that holds megabytes makes SQLite read them and, when the record changes size,
    rewrite them. ``refs = 0`` is garbage awaiting a reclaim, not an error.

    ``garbage_since`` says for how long: the moment (Unix seconds, UTC) the count last reached zero,
    or the moment the blob was made when it was made with nothing referring to it. The database
    writes it (a trigger, and the column's default), not the reclaimer: the age of the garbage must
    be known when the reclaimer is what has stopped. It means something only while ``refs = 0``; a
    blob that is referred to again keeps its old value until the count next reaches zero.
    """

    __tablename__ = "blob"
    __table_args__ = (
        CheckConstraint("refs >= 0", name="ck_blob_refs"),
        CheckConstraint("length(sha256) = 32", name="ck_blob_sha"),
        UniqueConstraint("sha256", name="uq_blob_sha256"),
        # The reclaim's work list: the blobs nothing refers to.
        Index("ix_blob_garbage", "id", sqlite_where=text("refs = 0")),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    sha256: Mapped[bytes] = mapped_column(LargeBinary(32))
    #: The length of the bytes in ``blob_data``, in bytes.
    size: Mapped[int] = mapped_column(BigInteger)
    refs: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    #: Since when nothing has referred to the blob, in Unix seconds (see the class).
    garbage_since: Mapped[int] = mapped_column(
        BigInteger, server_default=text("(CAST(strftime('%s', 'now') AS INTEGER))")
    )


class BlobData(Base):
    """The bytes of a :class:`Blob`: INSERTed once, DELETEd once, never UPDATEd (a trigger says no).

    Incremental blob I/O writes them into a row INSERTed as ``zeroblob(N)``; that is no UPDATE.
    """

    __tablename__ = "blob_data"

    blob_id: Mapped[int] = mapped_column(ForeignKey("blob.id"), primary_key=True)
    data: Mapped[bytes] = mapped_column(LargeBinary, deferred=True)


# The triggers are created with their tables, from the one definition that migration M1 executes
# too (``blobtriggers``). Each is listened for on its own table, so it runs exactly when that table
# is created: ``create_all`` on a database that has the tables (the server's start-up) creates none,
# and one on a new database creates all twelve, ``blob`` first (the foreign keys order the tables).
# (``DDL`` formats its text with ``%``, and the stamp's ``strftime('%s', ...)`` has one.)
for _trigger in TRIGGERS:
    event.listen(
        Base.metadata.tables[_trigger.table],
        "after_create",
        DDL(_trigger.sql.replace("%", "%%")).execute_if(dialect="sqlite"),
    )

# What an instance holds of a message or a file that is not a column goes with its columns when they
# are expired (a rollback, a refresh): see the accessor.
accessor.install(Item, Attachment, OutboundMessage)
