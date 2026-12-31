"""Fixtures for the Mail tests: a mailbox filled through ``delivery.deliver``."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from email.utils import format_datetime
from typing import Any

from sqlalchemy import insert, select, update

from pyexchangeserver.delivery import deliver
from pyexchangeserver.store import (
    Folder,
    Item,
    ItemProperty,
    Mailbox,
    SpecialFolder,
    create_folder,
    create_item,
    session_scope,
    update_item,
)
from pyexchangeserver.store.constants import PT_UNICODE
from pyexchangeserver.store.service import folder_by_role

from ..harness import WebHarness

#: A 1x1 PNG, for inline and attached images.
PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000d4944415478da63f8ffff3f0005fe02fea7b5a16f0000000049454e44ae426082"
)


def build_message(
    *,
    sender: str = "Bob Sender <bob@example.net>",
    to: str = "alice@example.invalid",
    cc: str | None = None,
    subject: str = "Hello",
    text: str | None = "Plain body.\n",
    html: str | None = None,
    message_id: str | None = None,
    in_reply_to: str | None = None,
    references: str | None = None,
    age: timedelta = timedelta(minutes=5),
    inline_image: tuple[str, bytes] | None = None,
    attachments: list[tuple[str, str, bytes]] | None = None,
    extra_headers: dict[str, str] | None = None,
) -> bytes:
    message = EmailMessage()
    message["From"] = sender
    message["To"] = to
    if cc:
        message["Cc"] = cc
    message["Subject"] = subject
    message["Date"] = format_datetime(datetime.now(UTC) - age)
    message["Message-ID"] = message_id or f"<{abs(hash((subject, age, sender)))}@t.invalid>"
    if in_reply_to:
        message["In-Reply-To"] = in_reply_to
    if references:
        message["References"] = references
    for name, value in (extra_headers or {}).items():
        message[name] = value
    if html is not None:
        message.set_content(text or "see html")
        message.add_alternative(html, subtype="html")
        if inline_image is not None:
            cid, data = inline_image
            html_part = message.get_body(preferencelist=("html",))
            assert html_part is not None
            html_part.add_related(data, "image", "png", cid=f"<{cid}>", disposition="inline")
    elif text is not None:
        message.set_content(text)
    for name, content_type, data in attachments or []:
        main, _, sub = content_type.partition("/")
        message.add_attachment(data, maintype=main, subtype=sub, filename=name)
    return message.as_bytes()


class Mail:
    """The store seen the way the Mail tests need it: deliver, flag, read, folders."""

    def __init__(self, harness: WebHarness) -> None:
        assert harness.user is not None
        self.harness = harness
        self.mailbox_id = harness.user.mailbox_id
        self.user_id = harness.user.user_id
        self.address = harness.user.address

    def fid(self, role: SpecialFolder) -> int:
        with session_scope(self.harness.factory) as session:
            folder = folder_by_role(session, self.mailbox_id, role)
            assert folder is not None
            return folder.fid

    def new_folder(self, name: str, parent_fid: int | None = None) -> int:
        with session_scope(self.harness.factory) as session:
            if parent_fid is None:
                root = folder_by_role(session, self.mailbox_id, SpecialFolder.ROOT)
                assert root is not None
                parent_fid = root.fid
            return create_folder(
                session, mailbox_id=self.mailbox_id, parent_fid=parent_fid, display_name=name
            ).fid

    def deliver(
        self,
        raw: bytes | None = None,
        *,
        role: SpecialFolder = SpecialFolder.INBOX,
        fid: int | None = None,
        read: bool = False,
        age: timedelta = timedelta(minutes=5),
        received: datetime | None = None,
        **message: Any,
    ) -> int:
        """Deliver a message (received ``age`` ago); returns its ``mid``."""
        data = raw if raw is not None else build_message(age=age, **message)
        with session_scope(self.harness.factory) as session:
            mailbox = session.get(Mailbox, self.mailbox_id)
            assert mailbox is not None
            folder = (
                session.scalar(
                    select(Folder).where(Folder.mailbox_id == self.mailbox_id, Folder.fid == fid)
                )
                if fid is not None
                else None
            )
            item = deliver(
                session,
                mailbox,
                data,
                folder_role=role,
                folder=folder,
                received_at=received or datetime.now(UTC) - age,
            )
            if read:
                update_item(session, item, is_read=True)
            return item.mid

    def set_flag(self, mid: int, status: str = "2") -> None:
        import json

        from pyexchangeserver.eas.dataclasses.email import FLAG_KEY
        from pyexchangeserver.store import ItemProperty
        from pyexchangeserver.store.constants import PT_UNICODE

        with session_scope(self.harness.factory) as session:
            item = self.item(session, mid)
            item.properties.append(
                ItemProperty(
                    prop_key=FLAG_KEY,
                    prop_type=PT_UNICODE,
                    value_text=json.dumps({"Status": status, "FlagType": "Flag for follow up"}),
                )
            )
            from pyexchangeserver.store import touch_item

            touch_item(session, item)

    def item(self, session, mid: int) -> Item:  # noqa: ANN001
        item = session.scalar(
            select(Item).where(Item.mailbox_id == self.mailbox_id, Item.mid == mid)
        )
        assert item is not None
        return item

    def is_read(self, mid: int) -> bool:
        with session_scope(self.harness.factory) as session:
            return self.item(session, mid).is_read


def tomorrow() -> str:
    """A time for Send later, as its dialog gives it."""
    return (datetime.now(UTC) + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M")


def mids_in(mail: Mail, role) -> list[int]:  # noqa: ANN001
    """The ``mid`` of every message in a role folder, oldest first."""
    with session_scope(mail.harness.factory) as session:
        folder = folder_by_role(session, mail.mailbox_id, role)
        assert folder is not None
        return list(
            session.scalars(select(Item.mid).where(Item.folder_id == folder.id).order_by(Item.id))
        )


def mids_in_fid(mail: Mail, fid: int) -> list[int]:
    with session_scope(mail.harness.factory) as session:
        folder = session.scalar(
            select(Folder).where(Folder.mailbox_id == mail.mailbox_id, Folder.fid == fid)
        )
        assert folder is not None
        return list(
            session.scalars(select(Item.mid).where(Item.folder_id == folder.id).order_by(Item.id))
        )


def fill_folder(
    mail: Mail, fid: int, count: int, *, read: bool = False, first_mid: int = 100_000
) -> list[int]:
    """``count`` bare messages written straight into a folder (no delivery: thousands in a
    moment), with the ids ``first_mid`` ... and the mailbox's id counter moved past them. Returns
    the ``mid`` of each."""
    start = datetime(2026, 1, 1, tzinfo=UTC)
    with session_scope(mail.harness.factory) as session:
        folder = session.scalar(
            select(Folder).where(Folder.mailbox_id == mail.mailbox_id, Folder.fid == fid)
        )
        assert folder is not None
        session.execute(
            insert(Item),
            [
                {
                    "mailbox_id": mail.mailbox_id,
                    "folder_id": folder.id,
                    "mid": first_mid + n,
                    "message_class": "IPM.Note",
                    "added_to_folder_cn": 1,
                    "change_number": 1,
                    "subject": f"bulk {first_mid + n}",
                    "is_read": read,
                    "size": 100,
                    "date_received": start + timedelta(seconds=n),
                }
                for n in range(count)
            ],
        )
        session.execute(
            update(Mailbox)
            .where(Mailbox.id == mail.mailbox_id, Mailbox.next_object_id < first_mid + count + 1000)
            .values(next_object_id=first_mid + count + 1000)
        )
    return [first_mid + n for n in range(count)]


def add_contacts(mail: Mail, *people: tuple[str, str, str, str]) -> None:
    """Contacts of (first name, last name, File As, address)."""
    with session_scope(mail.harness.factory) as session:
        folder = folder_by_role(session, mail.mailbox_id, SpecialFolder.CONTACTS)
        assert folder is not None
        keys = ("FirstName", "LastName", "FileAs", "Email1Address")
        for person in people:
            create_item(
                session,
                folder=folder,
                message_class="IPM.Contact",
                properties=[
                    ItemProperty(prop_key=f"eas:Contacts:{k}", prop_type=PT_UNICODE, value_text=v)
                    for k, v in zip(keys, person, strict=True)
                    if v
                ],
            )
