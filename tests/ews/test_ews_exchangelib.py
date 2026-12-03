"""Acceptance: an independent client (exchangelib 5) on the CreateItem /
UpdateItem / SendItem path.

Apple Mail composes MIME and never edits a draft over EWS; exchangelib (and the EWS Managed API,
Outlook for Mac) does: it creates a draft from structured fields with attachments, edits it with
UpdateItem, attaches and detaches with CreateAttachment / DeleteAttachment, sends it with
SendItem, and answers messages with ReplyToItem / ForwardItem response objects. This is the
strongest available proof that the path works on the wire for a client that is not ours. The
exchangelib calls run in a worker thread while the aiohttp TestServer serves on the event loop
(plain HTTP, pinned Exchange2013_SP1, Basic auth, autodiscover off), as in
``test_ews_delegation_exchangelib``.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from email import message_from_bytes
from email.message import EmailMessage
from email.policy import default as default_policy
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.delivery import deliver
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    Item,
    Mailbox,
    OutboundMessage,
    SpecialFolder,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)
from pyexchangeserver.store.service import folder_by_role

exchangelib = pytest.importorskip("exchangelib")

OWNER = "alice@example.com"


class Served:
    def __init__(self, url: str, factory: sessionmaker[Session]) -> None:
        self.url = url
        self.factory = factory

    def account(self):  # type: ignore[no-untyped-def]
        from exchangelib import BASIC, Account, Build, Configuration, Credentials, Version

        config = Configuration(
            service_endpoint=self.url,
            credentials=Credentials(username=OWNER, password="pw"),
            auth_type=BASIC,
            version=Version(Build(15, 0, 1497, 0)),
        )
        return Account(
            primary_smtp_address=OWNER, config=config, access_type="delegate", autodiscover=False
        )

    def relayed(self) -> list[tuple[list[str], EmailMessage]]:
        with session_scope(self.factory) as session:
            out: list[tuple[list[str], EmailMessage]] = []
            for row in session.scalars(select(OutboundMessage).order_by(OutboundMessage.id)):
                parsed = message_from_bytes(row.mime_blob, policy=default_policy)
                assert isinstance(parsed, EmailMessage)
                out.append((json.loads(row.envelope_to), parsed))
            return out

    def subjects(self, role: SpecialFolder) -> list[str]:
        with session_scope(self.factory) as session:
            mailbox = session.scalar(select(Mailbox))
            assert mailbox is not None
            folder = folder_by_role(session, mailbox.id, role)
            assert folder is not None
            return [
                i.subject for i in session.scalars(select(Item).where(Item.folder_id == folder.id))
            ]


@pytest_asyncio.fixture
async def served(tmp_path: Path) -> AsyncIterator[Served]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'xl7.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, OWNER, "pw", display_name="Alice Example")
        session.flush()
    server = TestServer(build_ews_app(factory))
    await server.start_server()
    try:
        yield Served(str(server.make_url("/EWS/Exchange.asmx")), factory)
    finally:
        await server.close()


def _attachments(message: EmailMessage) -> dict[str, bytes]:
    found: dict[str, bytes] = {}
    for part in message.iter_attachments():
        payload = part.get_payload(decode=True)
        found[part.get_filename() or ""] = payload if isinstance(payload, bytes) else b""
    return found


def _text(message: EmailMessage) -> str:
    part = message.get_body(preferencelist=("plain", "html"))
    assert part is not None
    return part.get_content()


async def test_exchangelib_creates_edits_attaches_detaches_and_sends_a_draft(
    served: Served,
) -> None:
    def drive() -> None:
        from exchangelib import FileAttachment, Message
        from exchangelib import Mailbox as XlMailbox

        account = served.account()
        draft: Any = Message(
            account=account,
            folder=account.drafts,
            subject="Quarterly numbers",
            body="first draft",
            to_recipients=[XlMailbox(email_address="bob@example.net")],
            importance="High",
        )
        draft.attach(FileAttachment(name="numbers.txt", content=b"1,2,3\n"))
        draft.attach(FileAttachment(name="secret.txt", content=b"do not send"))
        draft.save()

        # Edit with UpdateItem: subject, body, recipients.
        draft.subject = "Quarterly numbers (final)"
        draft.body = "final text"
        draft.to_recipients = [XlMailbox(email_address="erin@example.org")]
        draft.save(update_fields=["subject", "body", "to_recipients"])
        # CreateAttachment / DeleteAttachment on the saved draft.
        draft.attach(FileAttachment(name="appendix.txt", content=b"extra"))
        draft.refresh()  # the attachment ids the server gave
        secret = next(a for a in draft.attachments if a.name == "secret.txt")
        draft.detach(secret)
        draft.send()  # SendItem

    await asyncio.to_thread(drive)

    ((envelope, wire),) = served.relayed()
    assert envelope == ["erin@example.org"]  # the EDITED recipient, not bob
    assert wire["Subject"] == "Quarterly numbers (final)"
    assert _text(wire).strip() == "final text"
    assert wire["Importance"] == "high"
    assert _attachments(wire) == {"numbers.txt": b"1,2,3\n", "appendix.txt": b"extra"}  # no secret
    assert served.subjects(SpecialFolder.DRAFTS) == []  # the draft was consumed


async def test_exchangelib_send_and_save_copy_of_a_new_message_keeps_its_attachment(
    served: Served,
) -> None:
    def drive() -> None:
        from exchangelib import FileAttachment, Message
        from exchangelib import Mailbox as XlMailbox

        account = served.account()
        message: Any = Message(
            account=account,
            folder=account.sent,
            subject="With a file",
            body="see attached",
            to_recipients=[XlMailbox(email_address="bob@example.net")],
            sensitivity="Private",
        )
        message.attach(FileAttachment(name="file.bin", content=b"\x00\x01\x02"))
        message.send_and_save()

    await asyncio.to_thread(drive)

    ((envelope, wire),) = served.relayed()
    assert envelope == ["bob@example.net"]
    assert _attachments(wire) == {"file.bin": b"\x00\x01\x02"}
    assert wire["Sensitivity"] == "Private"
    assert served.subjects(SpecialFolder.SENT) == ["With a file"]


async def test_exchangelib_reply_and_forward_use_the_response_objects(served: Served) -> None:
    original = EmailMessage()
    original["From"] = "Bob Remote <bob@example.net>"
    original["To"] = OWNER
    original["Subject"] = "Budget"
    original["Message-ID"] = "<budget-xl@example.net>"
    original.set_content("numbers inside")
    original.add_attachment(b"%PDF", maintype="application", subtype="pdf", filename="b.pdf")
    with session_scope(served.factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        deliver(session, mailbox, original.as_bytes())

    def drive() -> None:
        from exchangelib import Mailbox as XlMailbox

        account = served.account()
        received: Any = account.inbox.all()[0]
        received.reply(subject="RE: Budget", body="thanks, got it")
        received.forward(
            subject="FW: Budget",
            body="for your eyes",
            to_recipients=[XlMailbox(email_address="fay@example.org")],
        )

    await asyncio.to_thread(drive)

    (reply_env, reply), (forward_env, forward) = served.relayed()
    assert reply_env == ["bob@example.net"]
    assert reply["In-Reply-To"] == "<budget-xl@example.net>"
    assert _text(reply).startswith("thanks, got it")
    assert "numbers inside" in _text(reply)
    assert forward_env == ["fay@example.org"]
    assert _attachments(forward) == {"b.pdf": b"%PDF"}


async def test_exchangelib_accepts_an_invitation_with_a_comment(served: Served) -> None:
    """The live staging repro (2026-10-14): AcceptItem with a Body sent the REPLY without it."""
    from pyexchangeserver.content.imip import Party, build_meeting_email, build_vcalendar

    organizer = Party(email="carol@remote.example", name="Carol")
    alice = Party(email=OWNER, name="Alice")
    invitation = build_meeting_email(
        organizer=organizer,
        attendees=[alice],
        subject="Design review",
        method="REQUEST",
        vcalendar=build_vcalendar(
            uid="xl-uid-1",
            dtstamp="20260709T120000Z",
            dtstart="20260720T160000Z",
            dtend="20260720T170000Z",
            summary="Design review",
            organizer=organizer,
            attendees=[alice],
        ),
    )
    with session_scope(served.factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        deliver(session, mailbox, invitation)

    def drive() -> None:
        account = served.account()
        request: Any = next(i for i in account.inbox.all() if i.subject == "Design review")
        request.accept(body="Looking forward to it.")

    await asyncio.to_thread(drive)

    ((envelope, reply),) = served.relayed()
    assert envelope == ["carol@remote.example"]
    calendar = next(p for p in reply.walk() if p.get_content_type() == "text/calendar")
    text = calendar.get_content()
    assert "PARTSTAT=ACCEPTED" in text and "COMMENT:Looking forward to it." in text
    # worded for the answer, the attendee's own words as the last paragraph
    assert "has accepted this meeting." in _text(reply)
    assert _text(reply).rstrip().endswith("Looking forward to it.")


async def test_exchangelib_saves_a_meeting_without_sending_and_sends_it_later(
    served: Served,
) -> None:
    def drive() -> None:
        from exchangelib import CalendarItem, EWSDateTime, EWSTimeZone
        from exchangelib.items import SEND_ONLY_TO_ALL, SEND_TO_NONE
        from exchangelib.properties import Attendee
        from exchangelib.properties import Mailbox as XlMailbox

        account = served.account()
        zone = EWSTimeZone("UTC")
        meeting: Any = CalendarItem(
            account=account,
            folder=account.calendar,
            subject="Planning",
            start=EWSDateTime(2026, 7, 20, 16, 0, tzinfo=zone),
            end=EWSDateTime(2026, 7, 20, 17, 0, tzinfo=zone),
            required_attendees=[
                Attendee(
                    mailbox=XlMailbox(email_address="bob@example.net"), response_type="Unknown"
                )
            ],
        )
        meeting.save(send_meeting_invitations=SEND_TO_NONE)
        # Saved, nobody told: the guests are on the item.
        fetched: Any = account.calendar.get(id=meeting.id)
        assert [a.mailbox.email_address for a in fetched.required_attendees] == ["bob@example.net"]
        meeting.subject = "Planning (final)"
        meeting.save(update_fields=["subject"], send_meeting_invitations=SEND_ONLY_TO_ALL)

    assert served.relayed() == []
    await asyncio.to_thread(drive)

    ((envelope, invite),) = served.relayed()
    assert envelope == ["bob@example.net"]
    calendar = next(p for p in invite.walk() if p.get_content_type() == "text/calendar")
    assert "METHOD:REQUEST" in calendar.get_content()
    assert "SUMMARY:Planning (final)" in calendar.get_content()
