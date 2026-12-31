"""The EWS CreateItem / UpdateItem / SendItem path.

A draft edited over EWS is sent (and read back as MIME) as it is NOW, not as it was saved;
UpdateItem MessageDisposition SendOnly / SendAndSaveCopy sends; SendItem honours
SavedItemFolderId; ErrorMissingRecipients; the Bcc half of the recipient check. Later sections of
this file cover more of the path.

Driven by the Layer-2 synthetic EwsClient over an in-process aiohttp server, seeding through the
real CreateItem / deliver / store paths. Every response is XSD-validated by the suite's hook.
"""

from __future__ import annotations

import base64
import json
import logging
from collections.abc import AsyncIterator
from email import message_from_bytes
from email.message import EmailMessage
from email.policy import default as default_policy
from pathlib import Path
from xml.etree.ElementTree import Element
from xml.sax.saxutils import escape, quoteattr

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    Item,
    Mailbox,
    OutboundMessage,
    RecipientType,
    SpecialFolder,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)
from pyexchangeserver.store.service import folder_by_role
from raw_fields import AMAZON_SES_ID, MICROSOFT_365_ID, OUTLOOK_ID, raw_fields, raw_part_fields

Fixture = tuple[sessionmaker[Session], TestClient]

OWNER = "alice@example.com"
_PDF = b"%PDF-1.4 stable bytes\n"
_TXT = b"the quarterly numbers, unredacted\n"


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'b7.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, OWNER, "pw", display_name="Alice Example")
        create_user(session, "carol@example.com", "pw", display_name="Carol Local")
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def make_client(client: TestClient) -> EwsClient:
    return EwsClient(client, username=OWNER, password="pw")


def _m(local: str) -> str:
    return f"{{{NS_M}}}{local}"


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


def code_of(message: Element) -> str:
    node = message.find(_m("ResponseCode"))
    assert node is not None and node.text is not None
    return node.text


def item_id_of(message: Element) -> str:
    """The opaque ItemId of the single item a response message carries."""
    items = message.find(_m("Items"))
    assert items is not None, "missing <m:Items>"
    item = next(iter(items), None)
    assert item is not None, "<m:Items> is empty"
    node = item.find(_t("ItemId"))
    assert node is not None
    value = node.get("Id")
    assert value
    return value


def draft_mime(
    *,
    subject: str = "Original subject",
    body: str = "original body",
    to: str = "bob@example.net",
    attachments: tuple[tuple[str, bytes], ...] = (),
    extra: dict[str, str] | None = None,
) -> bytes:
    message = EmailMessage()
    message["From"] = f"Alice Example <{OWNER}>"
    if to:
        message["To"] = to
    message["Subject"] = subject
    message["Message-ID"] = "<draft-1@example.com>"
    for name, value in (extra or {}).items():
        message[name] = value
    message.set_content(body)
    for filename, content in attachments:
        message.add_attachment(
            content, maintype="application", subtype="octet-stream", filename=filename
        )
    return message.as_bytes()


async def save_draft(c: EwsClient, mime: bytes) -> str:
    (created,) = await c.create_item("SaveOnly", mime=mime, saved_folder="drafts")
    assert code_of(created) == "NoError"
    return item_id_of(created)


def set_field(field_uri: str, element: str) -> str:
    """A t:SetItemField on a Message: ``element`` is the complete value element."""
    return (
        f"<t:SetItemField><t:FieldURI FieldURI={quoteattr(field_uri)}/>"
        f"<t:Message>{element}</t:Message></t:SetItemField>"
    )


def delete_field(field_uri: str) -> str:
    return f"<t:DeleteItemField><t:FieldURI FieldURI={quoteattr(field_uri)}/></t:DeleteItemField>"


def subject_field(text: str) -> str:
    return set_field("item:Subject", f"<t:Subject>{escape(text)}</t:Subject>")


def body_field(text: str, body_type: str = "Text") -> str:
    return set_field("item:Body", f'<t:Body BodyType="{body_type}">{escape(text)}</t:Body>')


def mailboxes(*addresses: str) -> str:
    return "".join(
        f"<t:Mailbox><t:EmailAddress>{escape(a)}</t:EmailAddress></t:Mailbox>" for a in addresses
    )


async def update(
    c: EwsClient,
    item_id: str,
    *updates: str,
    disposition: str | None = "SaveOnly",
    saved_folder: str | None = None,
) -> Element:
    """One UpdateItem with a single ItemChange (AlwaysOverwrite: no ChangeKey bookkeeping)."""
    attrs = f" MessageDisposition={quoteattr(disposition)}" if disposition is not None else ""
    folder = ""
    if saved_folder is not None:
        folder = f"<m:SavedItemFolderId>{c._folder_ref(saved_folder)}</m:SavedItemFolderId>"
    body = (
        f'<m:UpdateItem ConflictResolution="AlwaysOverwrite"{attrs}>{folder}'
        f"<m:ItemChanges><t:ItemChange><t:ItemId Id={quoteattr(item_id)}/>"
        f"<t:Updates>{''.join(updates)}</t:Updates></t:ItemChange></m:ItemChanges>"
        "</m:UpdateItem>"
    )
    response = await c.call(body)
    (message,) = response.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}UpdateItemResponseMessage")
    return message


async def mime_of(c: EwsClient, item_id: str) -> EmailMessage:
    """The MimeContent GetItem serves for the item, parsed."""
    (got,) = await c.get_item(item_id, shape="IdOnly", include_mime=True)
    assert code_of(got) == "NoError"
    node = got.find(f".//{_t('MimeContent')}")
    assert node is not None and node.text
    parsed = message_from_bytes(base64.b64decode(node.text), policy=default_policy)
    assert isinstance(parsed, EmailMessage)
    return parsed


def queued(factory: sessionmaker[Session]) -> list[EmailMessage]:
    """Every message queued for relay, parsed, oldest first."""
    with session_scope(factory) as session:
        rows = session.scalars(select(OutboundMessage).order_by(OutboundMessage.id)).all()
        out: list[EmailMessage] = []
        for row in rows:
            parsed = message_from_bytes(row.mime_blob, policy=default_policy)
            assert isinstance(parsed, EmailMessage)
            out.append(parsed)
        return out


def envelopes(factory: sessionmaker[Session]) -> list[list[str]]:
    with session_scope(factory) as session:
        return [
            json.loads(row.envelope_to)
            for row in session.scalars(select(OutboundMessage).order_by(OutboundMessage.id))
        ]


def attachment_names(message: EmailMessage) -> list[tuple[str, bytes]]:
    found: list[tuple[str, bytes]] = []
    for part in message.iter_attachments():
        payload = part.get_payload(decode=True)
        found.append((part.get_filename() or "", payload if isinstance(payload, bytes) else b""))
    return found


def body_text(message: EmailMessage) -> str:
    part = message.get_body(preferencelist=("plain", "html"))
    assert part is not None
    return part.get_content().strip()


def folder_subjects(factory: sessionmaker[Session], role: SpecialFolder) -> list[str]:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner.has(primary_address=OWNER)))
        assert mailbox is not None
        folder = folder_by_role(session, mailbox.id, role)
        assert folder is not None
        return [
            row.subject for row in session.scalars(select(Item).where(Item.folder_id == folder.id))
        ]


def recipient_rows(factory: sessionmaker[Session], item_id: str) -> dict[RecipientType, list[str]]:
    from pyexchangeserver.ews.items import decode_item_id

    decoded = decode_item_id(item_id)
    assert decoded is not None
    with session_scope(factory) as session:
        item = session.scalar(
            select(Item).where(Item.mailbox_id == decoded[0], Item.mid == decoded[1])
        )
        assert item is not None
        rows: dict[RecipientType, list[str]] = {}
        for row in item.recipients:
            rows.setdefault(row.recipient_type, []).append(row.email_address)
        return rows


# --------------------------------------------------------------------------- #
# The draft is sent (and read back) as it is NOW
# --------------------------------------------------------------------------- #


async def test_k06_an_edited_subject_and_body_are_what_the_draft_sends(ews: Fixture) -> None:
    """The audit's p7 repro: SaveOnly draft (MimeContent), UpdateItem Subject + Body, SendItem --
    the queued MIME used to carry the ORIGINAL subject and body."""
    factory, client = ews
    c = make_client(client)
    draft_id = await save_draft(c, draft_mime())

    message = await update(c, draft_id, subject_field("EDITED subject"), body_field("EDITED body"))
    assert code_of(message) == "NoError"
    (sent,) = await c.send_item(draft_id)
    assert code_of(sent) == "NoError"

    (wire,) = queued(factory)
    assert wire["Subject"] == "EDITED subject"
    assert body_text(wire) == "EDITED body"
    # What the client wrote and the rows do not own survives the rewrite.
    assert wire["Message-ID"] == "<draft-1@example.com>"
    assert wire["To"] == "bob@example.net"


async def test_k06_get_item_mime_content_follows_the_edit(ews: Fixture) -> None:
    """GetItem(IncludeMimeContent) of an edited draft used to serve the stale blob next to an
    edited Subject element."""
    _, client = ews
    c = make_client(client)
    draft_id = await save_draft(c, draft_mime())

    await update(c, draft_id, subject_field("EDITED subject"), body_field("EDITED body"))

    served = await mime_of(c, draft_id)
    assert served["Subject"] == "EDITED subject"
    assert body_text(served) == "EDITED body"
    (got,) = await c.get_item(draft_id)
    subject = got.find(f".//{_t('Subject')}")
    assert subject is not None and subject.text == "EDITED subject"


async def test_k06_a_deleted_attachment_is_not_sent(ews: Fixture) -> None:
    """The audit's p10 repro: a MIME-embedded secret.bin, DeleteAttachment -> Success and an empty
    t:Attachments, yet the mail went out with secret.bin attached."""
    factory, client = ews
    c = make_client(client)
    draft_id = await save_draft(c, draft_mime(attachments=(("secret.bin", _TXT),)))
    (got,) = await c.get_item(draft_id)
    attached = got.find(f".//{_t('FileAttachment')}/{_t('AttachmentId')}")
    assert attached is not None

    (deleted,) = await c.delete_attachment(attached.get("Id") or "")
    assert code_of(deleted) == "NoError"
    served = await mime_of(c, draft_id)
    assert attachment_names(served) == []  # the MIME a client reads back agrees
    (sent,) = await c.send_item(draft_id)
    assert code_of(sent) == "NoError"

    (wire,) = queued(factory)
    assert attachment_names(wire) == []


async def test_k06_deleting_an_embedded_attachment_keeps_the_added_one(ews: Fixture) -> None:
    """One embedded + one CreateAttachment'd file: deleting the embedded one used to drop the
    added one too (embedded=2, rows=1)."""
    factory, client = ews
    c = make_client(client)
    draft_id = await save_draft(c, draft_mime(attachments=(("embedded.bin", _TXT),)))
    (added,) = await c.create_attachment(draft_id, "added.pdf", "application/pdf", _PDF)
    assert code_of(added) == "NoError"
    (got,) = await c.get_item(draft_id)
    added_id = added.find(f".//{_t('AttachmentId')}")
    assert added_id is not None
    embedded_id = next(
        a.get("Id") or ""
        for a in got.findall(f".//{_t('FileAttachment')}/{_t('AttachmentId')}")
        if a.get("Id") != added_id.get("Id")
    )

    (deleted,) = await c.delete_attachment(embedded_id)
    assert code_of(deleted) == "NoError"
    (sent,) = await c.send_item(draft_id)
    assert code_of(sent) == "NoError"

    (wire,) = queued(factory)
    assert attachment_names(wire) == [("added.pdf", _PDF)]


async def test_k06_a_created_attachment_is_in_the_mime_a_client_reads_back(ews: Fixture) -> None:
    _, client = ews
    c = make_client(client)
    draft_id = await save_draft(c, draft_mime())

    (added,) = await c.create_attachment(draft_id, "report.pdf", "application/pdf", _PDF)
    assert code_of(added) == "NoError"

    served = await mime_of(c, draft_id)
    assert attachment_names(served) == [("report.pdf", _PDF)]
    assert body_text(served) == "original body"


async def test_k06_the_clients_own_headers_survive_an_edit(ews: Fixture) -> None:
    """A Mac-style draft carries headers no row owns (X-Uniform-Type-Identifier, Importance ...):
    an edit rewrites the message from its rows but keeps what the client wrote."""
    factory, client = ews
    c = make_client(client)
    draft_id = await save_draft(
        c,
        draft_mime(
            extra={
                "X-Uniform-Type-Identifier": "com.apple.mail-draft",
                "X-Universally-Unique-Identifier": "8D2B6C0E-0000-4000-8000-000000000001",
                "Importance": "high",
                "In-Reply-To": "<orig@example.net>",
                "References": "<a@example.net> <orig@example.net>",
            }
        ),
    )

    await update(c, draft_id, subject_field("EDITED subject"))
    await c.send_item(draft_id)

    (wire,) = queued(factory)
    assert wire["Subject"] == "EDITED subject"
    assert wire["X-Uniform-Type-Identifier"] == "com.apple.mail-draft"
    assert wire["X-Universally-Unique-Identifier"] == "8D2B6C0E-0000-4000-8000-000000000001"
    assert wire["Importance"] == "high"
    assert wire["In-Reply-To"] == "<orig@example.net>"
    assert wire["References"] == "<a@example.net> <orig@example.net>"


async def test_k06_a_signed_draft_is_relayed_exactly_as_stored(ews: Fixture) -> None:
    """A rewrite would break a signature, so a signed message is never recomposed -- even with
    rows that moved on."""
    factory, client = ews
    c = make_client(client)
    signed = (
        f"From: Alice Example <{OWNER}>\r\n"
        "To: bob@example.net\r\n"
        "Subject: Signed\r\n"
        "Message-ID: <signed-1@example.com>\r\n"
        'Content-Type: multipart/signed; protocol="application/pkcs7-signature"; '
        'micalg=sha-256; boundary="SIG"\r\n\r\n'
        "--SIG\r\nContent-Type: text/plain\r\n\r\nsigned body\r\n"
        "--SIG\r\nContent-Type: application/pkcs7-signature; name=smime.p7s\r\n"
        "Content-Transfer-Encoding: base64\r\n\r\nAAAA\r\n--SIG--\r\n"
    ).encode()
    draft_id = await save_draft(c, signed)
    await c.create_attachment(draft_id, "extra.pdf", "application/pdf", _PDF)

    (sent,) = await c.send_item(draft_id)
    assert code_of(sent) == "NoError"

    (wire,) = queued(factory)
    assert wire.get_content_type() == "multipart/signed"
    assert [name for name, _ in attachment_names(wire) if name == "extra.pdf"] == []


# --------------------------------------------------------------------------- #
# SavedItemFolderId / ErrorMissingRecipients / Bcc
# --------------------------------------------------------------------------- #


async def test_k79_send_item_files_the_copy_in_saved_item_folder_id(ews: Fixture) -> None:
    """SendItem ignored SavedItemFolderId: SaveItemToFolder=true + SavedItemFolderId=inbox still
    filed the copy in Sent Items."""
    factory, client = ews
    c = make_client(client)
    draft_id = await save_draft(c, draft_mime(subject="Copy here"))

    body = (
        '<m:SendItem SaveItemToFolder="true">'
        f"<m:ItemIds><t:ItemId Id={quoteattr(draft_id)}/></m:ItemIds>"
        f"<m:SavedItemFolderId>{c._folder_ref('inbox')}</m:SavedItemFolderId></m:SendItem>"
    )
    response = await c.call(body)
    (sent,) = response.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}SendItemResponseMessage")
    assert code_of(sent) == "NoError"

    assert "Copy here" in folder_subjects(factory, SpecialFolder.INBOX)
    assert "Copy here" not in folder_subjects(factory, SpecialFolder.SENT)
    assert "Copy here" not in folder_subjects(factory, SpecialFolder.DRAFTS)  # consumed


async def test_k79_save_item_to_folder_defaults_to_sent_items(ews: Fixture) -> None:
    factory, client = ews
    c = make_client(client)
    draft_id = await save_draft(c, draft_mime(subject="Sent copy"))

    (sent,) = await c.send_item(draft_id, save_to_sent=True)

    assert code_of(sent) == "NoError"
    assert folder_subjects(factory, SpecialFolder.SENT) == ["Sent copy"]


async def test_k79_a_saved_item_folder_without_save_item_to_folder_is_refused(
    ews: Fixture,
) -> None:
    """[MS-OXWSCDATA] ErrorInvalidSendItemSaveSettings: SavedItemFolderId in the request but
    SaveItemToFolder false."""
    factory, client = ews
    c = make_client(client)
    draft_id = await save_draft(c, draft_mime())

    body = (
        '<m:SendItem SaveItemToFolder="false">'
        f"<m:ItemIds><t:ItemId Id={quoteattr(draft_id)}/></m:ItemIds>"
        f"<m:SavedItemFolderId>{c._folder_ref('sentitems')}</m:SavedItemFolderId></m:SendItem>"
    )
    response = await c.call(body)
    (sent,) = response.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}SendItemResponseMessage")

    assert sent.get("ResponseClass") == "Error"
    assert code_of(sent) == "ErrorInvalidSendItemSaveSettings"
    assert queued(factory) == []  # nothing was sent, the draft is still there
    assert "Original subject" in folder_subjects(factory, SpecialFolder.DRAFTS)


async def test_send_item_of_a_recipient_less_draft_is_error_missing_recipients(
    ews: Fixture,
) -> None:
    """MS-OXWSMSG S05_TC01: SendItem of a draft with no recipients is not Success, and the draft
    is not consumed (the case deletes it afterwards)."""
    factory, client = ews
    c = make_client(client)
    draft_id = await save_draft(c, draft_mime(to=""))

    (sent,) = await c.send_item(draft_id)

    assert sent.get("ResponseClass") == "Error"
    assert code_of(sent) == "ErrorMissingRecipients"
    assert queued(factory) == []
    (still,) = await c.get_item(draft_id, shape="IdOnly")
    assert code_of(still) == "NoError"


def draft_for(entries: str, field: str = "To") -> bytes:
    """A draft with ``entries`` in that field, as they were typed."""
    head, blank, body = draft_mime(to="" if field == "To" else "cy@example.net").partition(b"\n\n")
    return head + f"\n{field}: {entries}".encode() + blank + body


#: What is typed for a person, and how the draft with it is saved. (The reader of a message leaves
#: an entry like "ben@" out, so that the draft names nobody there.)
TYPED = [
    ("Ben Moor", "as a message"),
    ("Ben", "as a message"),
    ("Ben Moor", "field by field"),
    ("ben@", "field by field"),
    ("@example.net", "field by field"),
    ("ben moor@example.net", "field by field"),
]


@pytest.mark.parametrize("field", ["To", "Cc", "Bcc"])
@pytest.mark.parametrize(("typed", "saved"), TYPED)
async def test_a_draft_for_somebody_without_an_address_is_not_sent(
    ews: Fixture, typed: str, saved: str, field: str
) -> None:
    """It went to the others, and what was typed for him, on the phone or in webmail, went into the
    queue as if it were an address. Nobody gets anything now, and the draft stays as it is."""
    factory, client = ews
    c = make_client(client)
    if saved == "as a message":
        draft_id = await save_draft(c, draft_for(f"Ann <ann@example.net>, {typed}", field))
    else:
        draft_id = await save_draft(c, draft_mime(to="cy@example.net"))
        kind = f"{field}Recipients"
        people = f"<t:{kind}>{mailboxes('ann@example.net', typed)}</t:{kind}>"
        done = await update(c, draft_id, set_field(f"message:{kind}", people))
        assert code_of(done) == "NoError"
    before = recipient_rows(factory, draft_id)
    assert typed in [address for found in before.values() for address in found]

    answers = [(await c.send_item(draft_id, save_to_sent=True))[0]]
    for disposition in ("SendOnly", "SendAndSaveCopy"):
        answers.append(await update(c, draft_id, subject_field("New"), disposition=disposition))

    assert [code_of(answer) for answer in answers] == ["ErrorInvalidRecipients"] * 3
    assert queued(factory) == [] and folder_subjects(factory, SpecialFolder.SENT) == []
    assert folder_subjects(factory, SpecialFolder.DRAFTS) == ["New"], "the edit is kept"
    assert recipient_rows(factory, draft_id) == before


async def test_a_draft_goes_once_everybody_has_an_address(ews: Fixture) -> None:
    """What an address looks like is not judged beyond that: a name without a dot is one inside a
    network, and a local part may be quoted."""
    factory, client = ews
    c = make_client(client)
    draft_id = await save_draft(c, draft_for("ann@example.net, Ben Moor"))
    everybody = ["ann@example.net", "ben@intranet", '"ben moor"@example.net']
    xml = f"<t:ToRecipients>{mailboxes(*everybody)}</t:ToRecipients>"
    sent = await update(
        c, draft_id, set_field("message:ToRecipients", xml), disposition="SendAndSaveCopy"
    )
    assert code_of(sent) == "NoError"
    assert envelopes(factory) == [everybody]
    assert folder_subjects(factory, SpecialFolder.DRAFTS) == []


async def test_a_finished_message_with_such_an_entry_goes_as_ever(ews: Fixture) -> None:
    """The program that hands it in has decided. The sender gets a report for that entry."""
    factory, client = ews
    c = make_client(client)
    (sent,) = await c.create_item("SendAndSaveCopy", mime=draft_for("ann@example.net, Ben Moor"))
    assert code_of(sent) == "NoError"
    assert envelopes(factory) == [["ann@example.net", "Ben Moor"]]


async def test_k81_a_mime_drafts_bcc_header_is_a_bcc_row(ews: Fixture) -> None:
    """A SaveOnly draft created from ready-made MIME carried no BccRecipients, so a structured
    client could neither see nor remove the blind recipient (SendItem still sent to it)."""
    factory, client = ews
    c = make_client(client)
    draft_id = await save_draft(c, draft_mime(extra={"Bcc": "Dave <dave@example.org>"}))

    (got,) = await c.get_item(draft_id)
    blind = got.findall(f".//{_t('BccRecipients')}/{_t('Mailbox')}/{_t('EmailAddress')}")
    assert [node.text for node in blind] == ["dave@example.org"]
    assert recipient_rows(factory, draft_id)[RecipientType.BCC] == ["dave@example.org"]

    await c.send_item(draft_id)
    assert envelopes(factory) == [["bob@example.net", "dave@example.org"]]


async def test_k81_removing_the_bcc_row_removes_the_blind_recipient_from_the_send(
    ews: Fixture,
) -> None:
    factory, client = ews
    c = make_client(client)
    draft_id = await save_draft(c, draft_mime(extra={"Bcc": "dave@example.org"}))

    message = await update(c, draft_id, delete_field("message:BccRecipients"))
    assert code_of(message) == "NoError"
    served = await mime_of(c, draft_id)
    assert served["Bcc"] is None

    await c.send_item(draft_id)
    assert envelopes(factory) == [["bob@example.net"]]


# --------------------------------------------------------------------------- #
# UpdateItem on a Message writes the fields a client may write
# --------------------------------------------------------------------------- #


async def get_props(c: EwsClient, item_id: str, *field_uris: str) -> Element:
    """The item element GetItem answers for an IdOnly shape asking for ``field_uris``."""
    paths = "".join(f"<t:FieldURI FieldURI={quoteattr(uri)}/>" for uri in field_uris)
    response = await c.call(
        "<m:GetItem><m:ItemShape><t:BaseShape>IdOnly</t:BaseShape>"
        f"<t:AdditionalProperties>{paths}</t:AdditionalProperties></m:ItemShape>"
        f"<m:ItemIds><t:ItemId Id={quoteattr(item_id)}/></m:ItemIds></m:GetItem>"
    )
    (message,) = response.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}GetItemResponseMessage")
    assert code_of(message) == "NoError"
    items = message.find(_m("Items"))
    assert items is not None
    (item,) = list(items)
    return item


def addresses_of(item: Element, tag: str) -> list[str]:
    return [
        node.text or "" for node in item.findall(f"{_t(tag)}/{_t('Mailbox')}/{_t('EmailAddress')}")
    ]


async def test_k27_recipient_edits_reach_the_rows_the_mime_and_the_send(ews: Fixture) -> None:
    """message:ToRecipients / CcRecipients / ReplyTo answered Success and changed nothing."""
    factory, client = ews
    c = make_client(client)
    draft_id = await save_draft(c, draft_mime())

    message = await update(
        c,
        draft_id,
        set_field(
            "message:ToRecipients",
            f"<t:ToRecipients>{mailboxes('erin@example.org')}</t:ToRecipients>",
        ),
        set_field(
            "message:CcRecipients",
            f"<t:CcRecipients>{mailboxes('fay@example.org')}</t:CcRecipients>",
        ),
        set_field("message:ReplyTo", f"<t:ReplyTo>{mailboxes('team@example.org')}</t:ReplyTo>"),
    )
    assert code_of(message) == "NoError"

    item = await get_props(
        c, draft_id, "message:ToRecipients", "message:CcRecipients", "message:ReplyTo"
    )
    assert addresses_of(item, "ToRecipients") == ["erin@example.org"]
    assert addresses_of(item, "CcRecipients") == ["fay@example.org"]
    assert addresses_of(item, "ReplyTo") == ["team@example.org"]
    served = await mime_of(c, draft_id)
    assert (served["To"], served["Cc"], served["Reply-To"]) == (
        "erin@example.org",
        "fay@example.org",
        "team@example.org",
    )
    await c.send_item(draft_id)
    assert envelopes(factory) == [["erin@example.org", "fay@example.org"]]
    (wire,) = queued(factory)
    assert wire["Reply-To"] == "team@example.org"


async def test_k27_append_adds_recipients_and_delete_empties_the_list(ews: Fixture) -> None:
    _, client = ews
    c = make_client(client)
    draft_id = await save_draft(c, draft_mime())

    appended = (
        '<t:AppendToItemField><t:FieldURI FieldURI="message:ToRecipients"/><t:Message>'
        f"<t:ToRecipients>{mailboxes('bob@example.net', 'erin@example.org')}</t:ToRecipients>"
        "</t:Message></t:AppendToItemField>"
    )
    assert code_of(await update(c, draft_id, appended)) == "NoError"
    item = await get_props(c, draft_id, "message:ToRecipients")
    assert addresses_of(item, "ToRecipients") == ["bob@example.net", "erin@example.org"]

    assert code_of(await update(c, draft_id, delete_field("message:ToRecipients"))) == "NoError"
    item = await get_props(c, draft_id, "message:ToRecipients")
    assert addresses_of(item, "ToRecipients") == []
    assert (await mime_of(c, draft_id))["To"] is None


async def test_k27_a_mailbox_without_an_address_is_error_invalid_recipients(ews: Fixture) -> None:
    _, client = ews
    c = make_client(client)
    draft_id = await save_draft(c, draft_mime())

    message = await update(
        c,
        draft_id,
        set_field(
            "message:ToRecipients",
            "<t:ToRecipients><t:Mailbox><t:Name>Nobody</t:Name></t:Mailbox></t:ToRecipients>",
        ),
    )

    assert message.get("ResponseClass") == "Error"
    assert code_of(message) == "ErrorInvalidRecipients"
    item = await get_props(c, draft_id, "message:ToRecipients")
    assert addresses_of(item, "ToRecipients") == ["bob@example.net"]  # atomic: untouched


async def test_k27_importance_and_sensitivity_are_stored_served_and_sent(ews: Fixture) -> None:
    factory, client = ews
    c = make_client(client)
    draft_id = await save_draft(c, draft_mime())
    before = await get_props(c, draft_id, "item:Importance", "item:Sensitivity")
    assert before.findtext(_t("Importance")) == "Normal"

    message = await update(
        c,
        draft_id,
        set_field("item:Importance", "<t:Importance>High</t:Importance>"),
        set_field("item:Sensitivity", "<t:Sensitivity>Private</t:Sensitivity>"),
    )
    assert code_of(message) == "NoError"

    after = await get_props(c, draft_id, "item:Importance", "item:Sensitivity")
    assert after.findtext(_t("Importance")) == "High"
    assert after.findtext(_t("Sensitivity")) == "Private"
    served = await mime_of(c, draft_id)
    assert (served["Importance"], served["X-Priority"], served["Sensitivity"]) == (
        "high",
        "1 (Highest)",
        "Private",
    )
    await c.send_item(draft_id)
    (wire,) = queued(factory)
    assert wire["Importance"] == "high" and wire["Sensitivity"] == "Private"


async def test_k27_deleting_importance_returns_it_to_normal(ews: Fixture) -> None:
    _, client = ews
    c = make_client(client)
    draft_id = await save_draft(c, draft_mime())
    await update(c, draft_id, set_field("item:Importance", "<t:Importance>Low</t:Importance>"))
    assert (await mime_of(c, draft_id))["Importance"] == "low"

    await update(c, draft_id, delete_field("item:Importance"))

    served = await mime_of(c, draft_id)
    assert served["Importance"] is None and served["X-Priority"] is None
    item = await get_props(c, draft_id, "item:Importance")
    assert item.findtext(_t("Importance")) == "Normal"


async def test_k27_a_received_messages_importance_is_stored_without_rewriting_its_mime(
    ews: Fixture,
) -> None:
    """A received message's bytes are what arrived (DKIM, ARC): flagging it important changes the
    item, not the stored MIME."""
    factory, client = ews
    c = make_client(client)
    from pyexchangeserver.delivery import deliver
    from pyexchangeserver.ews.items import encode_item_id

    received = EmailMessage()
    received["From"] = "bob@example.net"
    received["To"] = OWNER
    received["Subject"] = "Hello"
    received["Message-ID"] = "<in-1@example.net>"
    received.set_content("hi")
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner.has(primary_address=OWNER)))
        assert mailbox is not None
        item = deliver(session, mailbox, received.as_bytes())
        item_id = encode_item_id(mailbox.id, item.mid)
    stored_before = (await mime_of(c, item_id)).as_bytes()

    message = await update(
        c, item_id, set_field("item:Importance", "<t:Importance>High</t:Importance>")
    )

    assert code_of(message) == "NoError"
    after = await get_props(c, item_id, "item:Importance")
    assert after.findtext(_t("Importance")) == "High"
    assert (await mime_of(c, item_id)).as_bytes() == stored_before


async def test_k27_importance_of_received_mail_follows_its_header(ews: Fixture) -> None:
    """A message nobody edited answers with what its own headers say."""
    factory, client = ews
    c = make_client(client)
    from pyexchangeserver.delivery import deliver
    from pyexchangeserver.ews.items import encode_item_id

    received = EmailMessage()
    received["From"] = "bob@example.net"
    received["To"] = OWNER
    received["Subject"] = "Urgent"
    received["X-Priority"] = "1 (Highest)"
    received["Sensitivity"] = "Company-Confidential"
    received.set_content("hi")
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner.has(primary_address=OWNER)))
        assert mailbox is not None
        item_id = encode_item_id(mailbox.id, deliver(session, mailbox, received.as_bytes()).mid)

    item = await get_props(c, item_id, "item:Importance", "item:Sensitivity")

    assert item.findtext(_t("Importance")) == "High"
    assert item.findtext(_t("Sensitivity")) == "Confidential"


async def test_k27_read_receipt_request_becomes_the_header_and_cannot_change_once_sent(
    ews: Fixture,
) -> None:
    factory, client = ews
    c = make_client(client)
    from pyexchangeserver.delivery import deliver
    from pyexchangeserver.ews.items import encode_item_id

    draft_id = await save_draft(c, draft_mime())
    receipt = set_field(
        "message:IsReadReceiptRequested",
        "<t:IsReadReceiptRequested>true</t:IsReadReceiptRequested>",
    )
    assert code_of(await update(c, draft_id, receipt)) == "NoError"
    item = await get_props(c, draft_id, "message:IsReadReceiptRequested")
    assert item.findtext(_t("IsReadReceiptRequested")) == "true"
    assert (await mime_of(c, draft_id))["Disposition-Notification-To"] == OWNER

    # A message that has been sent (it sits in the Inbox here) refuses the change.
    received = EmailMessage()
    received["From"] = "bob@example.net"
    received["To"] = OWNER
    received["Subject"] = "Sent already"
    received.set_content("hi")
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner.has(primary_address=OWNER)))
        assert mailbox is not None
        sent_id = encode_item_id(mailbox.id, deliver(session, mailbox, received.as_bytes()).mid)
    refused = await update(c, sent_id, receipt)
    assert refused.get("ResponseClass") == "Error"
    assert code_of(refused) == "ErrorInvalidPropertyUpdateSentMessage"


async def test_k27_in_reply_to_and_references_are_writable(ews: Fixture) -> None:
    factory, client = ews
    c = make_client(client)
    draft_id = await save_draft(c, draft_mime())

    for field_uri, element in (
        ("item:InReplyTo", "<t:InReplyTo>&lt;orig@example.net&gt;</t:InReplyTo>"),
        (
            "message:References",
            "<t:References>&lt;a@example.net&gt; &lt;orig@example.net&gt;</t:References>",
        ),
    ):
        message = await update(c, draft_id, set_field(field_uri, element))
        assert code_of(message) == "NoError"

    item = await get_props(c, draft_id, "item:InReplyTo", "message:References")
    assert item.findtext(_t("InReplyTo")) == "<orig@example.net>"
    assert item.findtext(_t("References")) == "<a@example.net> <orig@example.net>"
    await c.send_item(draft_id)
    (wire,) = queued(factory)
    assert wire["In-Reply-To"] == "<orig@example.net>"
    assert wire["References"] == "<a@example.net> <orig@example.net>"


async def test_k27_an_unmodelled_message_field_is_refused_not_swallowed(
    ews: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    """item:Culture is a writable property the server cannot store: on a Message that is the
    whole point of the change, so the change fails -- and nothing in it is applied."""
    _, client = ews
    c = make_client(client)
    draft_id = await save_draft(c, draft_mime())

    with caplog.at_level(logging.WARNING, logger="pyexchangeserver.ews.operations.updateitem"):
        message = await update(
            c,
            draft_id,
            subject_field("not applied"),
            set_field("item:Culture", "<t:Culture>fr-FR</t:Culture>"),
        )

    assert message.get("ResponseClass") == "Error"
    assert code_of(message) == "ErrorInvalidPropertySet"
    assert any(
        "field=item:Culture" in r.getMessage() and "reason=unmodelled" in r.getMessage()
        for r in caplog.records
    )
    assert (await mime_of(c, draft_id))["Subject"] == "Original subject"


async def test_k27_a_value_outside_the_enumeration_is_error_invalid_property_set(
    ews: Fixture,
) -> None:
    _, client = ews
    c = make_client(client)
    draft_id = await save_draft(c, draft_mime())

    message = await update(
        c, draft_id, set_field("item:Importance", "<t:Importance>Urgent</t:Importance>")
    )

    assert code_of(message) == "ErrorInvalidPropertySet"


# --------------------------------------------------------------------------- #
# UpdateItem MessageDisposition SendOnly / SendAndSaveCopy sends
# --------------------------------------------------------------------------- #


async def test_k07_update_item_send_only_sends_the_edited_draft(ews: Fixture) -> None:
    factory, client = ews
    c = make_client(client)
    draft_id = await save_draft(c, draft_mime())

    message = await update(c, draft_id, subject_field("Final subject"), disposition="SendOnly")

    assert message.get("ResponseClass") == "Success"
    assert code_of(message) == "NoError"
    (wire,) = queued(factory)
    assert wire["Subject"] == "Final subject"
    assert envelopes(factory) == [["bob@example.net"]]
    assert folder_subjects(factory, SpecialFolder.DRAFTS) == []  # consumed
    assert folder_subjects(factory, SpecialFolder.SENT) == []  # SendOnly keeps no copy
    items = message.find(_m("Items"))
    assert items is not None and len(items) == 0


async def test_k07_update_item_send_and_save_copy_files_the_copy_and_answers_its_id(
    ews: Fixture,
) -> None:
    factory, client = ews
    c = make_client(client)
    draft_id = await save_draft(c, draft_mime(extra={"Bcc": "dave@example.org"}))

    message = await update(c, draft_id, body_field("EDITED body"), disposition="SendAndSaveCopy")

    assert code_of(message) == "NoError"
    (wire,) = queued(factory)
    assert body_text(wire) == "EDITED body"
    assert wire["Bcc"] is None and envelopes(factory) == [["bob@example.net", "dave@example.org"]]
    assert folder_subjects(factory, SpecialFolder.SENT) == ["Original subject"]
    copy_id = item_id_of(message)
    (copy,) = await c.get_item(copy_id, shape="IdOnly")
    assert code_of(copy) == "NoError"
    assert recipient_rows(factory, copy_id)[RecipientType.BCC] == ["dave@example.org"]
    assert body_text(await mime_of(c, copy_id)) == "EDITED body"


async def test_k07_saved_item_folder_id_names_where_the_copy_goes(ews: Fixture) -> None:
    factory, client = ews
    c = make_client(client)
    draft_id = await save_draft(c, draft_mime(subject="Elsewhere"))

    message = await update(c, draft_id, disposition="SendAndSaveCopy", saved_folder="inbox")

    assert code_of(message) == "NoError"
    assert folder_subjects(factory, SpecialFolder.INBOX) == ["Elsewhere"]
    assert folder_subjects(factory, SpecialFolder.SENT) == []


async def test_k07_a_refused_send_keeps_the_edit_and_the_draft(ews: Fixture) -> None:
    factory, client = ews
    c = make_client(client)
    draft_id = await save_draft(c, draft_mime(to=""))

    message = await update(c, draft_id, subject_field("Typed so far"), disposition="SendOnly")

    assert message.get("ResponseClass") == "Error"
    assert code_of(message) == "ErrorMissingRecipients"
    assert queued(factory) == []
    assert (await mime_of(c, draft_id))["Subject"] == "Typed so far"


async def test_k07_save_only_and_an_absent_disposition_do_not_send(ews: Fixture) -> None:
    factory, client = ews
    c = make_client(client)
    draft_id = await save_draft(c, draft_mime())

    await update(c, draft_id, subject_field("One"), disposition="SaveOnly")
    await update(c, draft_id, subject_field("Two"), disposition=None)

    assert queued(factory) == []
    assert folder_subjects(factory, SpecialFolder.DRAFTS) == ["Two"]


async def test_k07_an_unknown_disposition_is_error_invalid_argument(ews: Fixture) -> None:
    _, client = ews
    c = make_client(client)
    draft_id = await save_draft(c, draft_mime())

    message = await update(c, draft_id, subject_field("x"), disposition="SendTwice")

    assert code_of(message) == "ErrorInvalidArgument"


# --------------------------------------------------------------------------- #
# A structured t:Message keeps its Attachments, Importance, Sensitivity, InReplyTo
# --------------------------------------------------------------------------- #


async def create(
    c: EwsClient,
    message_xml: str,
    disposition: str = "SaveOnly",
    *,
    saved_folder: str | None = None,
    element: str = "Message",
) -> Element:
    """One CreateItem of ``<t:{element}>message_xml</t:{element}>``; its response message."""
    folder = ""
    if saved_folder is not None:
        folder = f"<m:SavedItemFolderId>{c._folder_ref(saved_folder)}</m:SavedItemFolderId>"
    response = await c.call(
        f"<m:CreateItem MessageDisposition={quoteattr(disposition)}>{folder}"
        f"<m:Items><t:{element}>{message_xml}</t:{element}></m:Items></m:CreateItem>"
    )
    (message,) = response.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}CreateItemResponseMessage")
    return message


def file_attachment_xml(name: str, content: bytes, *, inline: bool = False, extra: str = "") -> str:
    encoded = base64.b64encode(content).decode("ascii")
    return (
        "<t:FileAttachment>"
        f"<t:Name>{escape(name)}</t:Name><t:ContentType>application/pdf</t:ContentType>{extra}"
        f"<t:IsInline>{'true' if inline else 'false'}</t:IsInline>"
        f"<t:Content>{encoded}</t:Content></t:FileAttachment>"
    )


def structured_xml(
    *,
    subject: str = "Structured",
    to: str = "bob@example.net",
    body: str = "see attached",
    tail: str = "",
    attachments: str = "",
) -> str:
    """A t:Message in schema order: Subject, Body, Attachments, then the MessageType tail."""
    recipients = f"<t:ToRecipients>{mailboxes(to)}</t:ToRecipients>" if to else ""
    return (
        f"<t:Subject>{escape(subject)}</t:Subject>"
        f'<t:Body BodyType="Text">{escape(body)}</t:Body>'
        f"{attachments}{tail}{recipients}"
    )


async def test_k44_structured_attachments_importance_sensitivity_in_reply_to_are_kept(
    ews: Fixture,
) -> None:
    """SaveOnly with a FileAttachment + Importance High + Sensitivity Private answered
    HasAttachments=false and Normal/Normal (exchangelib's save() with attachments)."""
    factory, client = ews
    c = make_client(client)
    message = await create(
        c,
        structured_xml(
            attachments=(
                "<t:Attachments>"
                + file_attachment_xml(
                    "report.pdf",
                    _PDF,
                    extra="<t:ContentLocation>http://x.example/r</t:ContentLocation>",
                )
                + "</t:Attachments>"
            ),
            tail=(
                "<t:Importance>High</t:Importance><t:Sensitivity>Private</t:Sensitivity>"
                "<t:InReplyTo>&lt;orig@example.net&gt;</t:InReplyTo>"
                "<t:IsReadReceiptRequested>true</t:IsReadReceiptRequested>"
            ),
        ),
    )
    assert code_of(message) == "NoError"
    item_id = item_id_of(message)

    item = await get_props(
        c,
        item_id,
        "item:HasAttachments",
        "item:Importance",
        "item:Sensitivity",
        "item:InReplyTo",
        "item:Attachments",
    )
    assert item.findtext(_t("HasAttachments")) == "true"
    assert item.findtext(_t("Importance")) == "High"
    assert item.findtext(_t("Sensitivity")) == "Private"
    assert item.findtext(_t("InReplyTo")) == "<orig@example.net>"
    assert item.findtext(f"{_t('Attachments')}/{_t('FileAttachment')}/{_t('Name')}") == "report.pdf"
    served = await mime_of(c, item_id)
    assert attachment_names(served) == [("report.pdf", _PDF)]
    assert (served["Importance"], served["X-Priority"], served["Sensitivity"]) == (
        "high",
        "1 (Highest)",
        "Private",
    )
    assert served["In-Reply-To"] == "<orig@example.net>"
    assert served["Disposition-Notification-To"] == OWNER
    # The content location the client sent is on the attachment row (delivery has no header for it).
    with session_scope(factory) as session:
        row = session.scalar(select(Item).where(Item.subject == "Structured"))
        assert row is not None
        assert [a.content_location for a in row.attachments] == ["http://x.example/r"]


async def test_k44_a_structured_send_carries_what_the_client_stated(ews: Fixture) -> None:
    factory, client = ews
    c = make_client(client)
    message = await create(
        c,
        structured_xml(
            attachments="<t:Attachments>"
            + file_attachment_xml("a.pdf", _PDF)
            + file_attachment_xml("b.pdf", _TXT)
            + "</t:Attachments>",
            tail="<t:Importance>Low</t:Importance>",
        ),
        "SendAndSaveCopy",
    )
    assert code_of(message) == "NoError"

    (wire,) = queued(factory)
    assert attachment_names(wire) == [("a.pdf", _PDF), ("b.pdf", _TXT)]
    assert wire["Importance"] == "low" and wire["X-Priority"] == "5 (Lowest)"
    # SendAndSaveCopy files the copy but returns no ItemId ([MS-OXWSMSG] R86): read it from Sent.
    from pyexchangeserver.ews.items import encode_item_id

    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        folder = folder_by_role(session, mailbox.id, SpecialFolder.SENT)
        assert folder is not None
        copy = session.scalar(select(Item).where(Item.folder_id == folder.id))
        assert copy is not None
        sent_id = encode_item_id(copy.mailbox_id, copy.mid)
    assert attachment_names(await mime_of(c, sent_id)) == [("a.pdf", _PDF), ("b.pdf", _TXT)]


async def test_k44_an_attachment_the_server_cannot_store_is_refused_not_dropped(
    ews: Fixture,
) -> None:
    factory, client = ews
    c = make_client(client)
    item_attachment = (
        "<t:Attachments><t:ItemAttachment><t:Name>fwd</t:Name>"
        "<t:Message><t:Subject>inner</t:Subject></t:Message></t:ItemAttachment></t:Attachments>"
    )
    refused = await create(c, structured_xml(attachments=item_attachment))
    assert refused.get("ResponseClass") == "Error"
    assert code_of(refused) == "ErrorInvalidArgument"

    broken = await create(
        c,
        structured_xml(
            attachments=(
                "<t:Attachments><t:FileAttachment><t:Name>x</t:Name>"
                "<t:Content>***not base64***</t:Content></t:FileAttachment></t:Attachments>"
            )
        ),
    )
    assert code_of(broken) == "ErrorInvalidArgument"
    assert folder_subjects(factory, SpecialFolder.DRAFTS) == []


async def test_k44_importance_outside_its_enumeration_is_error_invalid_value(
    ews: Fixture,
) -> None:
    _, client = ews
    c = make_client(client)

    message = await create(c, structured_xml(tail="<t:Importance>Urgent</t:Importance>"))

    assert code_of(message) == "ErrorInvalidValueForProperty"


# --------------------------------------------------------------------------- #
# ErrorMimeContentInvalid / ErrorInvalidRecipients on CreateItem
# --------------------------------------------------------------------------- #


async def test_create_item_with_content_that_is_not_a_message_is_error_mime_content_invalid(
    ews: Fixture,
) -> None:
    factory, client = ews
    c = make_client(client)
    for payload in (b"", b"   \r\n", b"this is not a mime message at all"):
        (message,) = await c.create_item("SaveOnly", mime=payload, saved_folder="drafts")
        assert message.get("ResponseClass") == "Error"
        assert code_of(message) == "ErrorMimeContentInvalid"
    assert folder_subjects(factory, SpecialFolder.DRAFTS) == []


async def test_create_item_with_bad_base64_keeps_its_own_code(ews: Fixture) -> None:
    _, client = ews
    c = make_client(client)

    # Base64 that cannot be decoded (a truncated final group) ...
    broken = await create(c, "<t:MimeContent>abcde</t:MimeContent>")
    # ... is not the same as text that decodes to nothing at all (no message).
    nothing = await create(c, "<t:MimeContent>***</t:MimeContent>")

    assert code_of(broken) == "ErrorMimeContentInvalidBase64String"
    assert code_of(nothing) == "ErrorMimeContentInvalid"


async def test_create_item_send_without_recipients_is_error_invalid_recipients(
    ews: Fixture,
) -> None:
    """[MS-OXWSCDATA] ErrorMissingRecipients: a CreateItem whose disposition sends answers
    ErrorInvalidRecipients when there is no one to send to."""
    factory, client = ews
    c = make_client(client)

    structured = await create(c, structured_xml(to=""), "SendOnly")
    (raw,) = await c.create_item("SendAndSaveCopy", mime=draft_mime(to=""))

    assert code_of(structured) == "ErrorInvalidRecipients"
    assert code_of(raw) == "ErrorInvalidRecipients"
    assert queued(factory) == []
    assert folder_subjects(factory, SpecialFolder.SENT) == []
    # Saving is not sending: a draft with nobody to send to is a draft.
    saved = await create(c, structured_xml(to=""), "SaveOnly")
    assert code_of(saved) == "NoError"


async def test_bcc_only_send_has_recipients(ews: Fixture) -> None:
    factory, client = ews
    c = make_client(client)

    message = await create(
        c,
        structured_xml(
            to="", tail=f"<t:BccRecipients>{mailboxes('dave@example.org')}</t:BccRecipients>"
        ),
        "SendOnly",
    )

    assert code_of(message) == "NoError"
    assert envelopes(factory) == [["dave@example.org"]]


# --------------------------------------------------------------------------- #
# A CalendarItem's attendees survive SendToNone -- "save the meeting, send it later"
# --------------------------------------------------------------------------- #


async def test_k28_attendees_are_kept_without_a_send_and_invited_by_a_later_update(
    ews: Fixture,
) -> None:
    factory, client = ews
    c = make_client(client)
    (created,) = await c.create_calendar_meeting(
        "Planning",
        "2026-07-20T16:00:00Z",
        "2026-07-20T17:00:00Z",
        required=["bob@example.net"],
        optional=["erin@example.org"],
        send_meeting_invitations="SendToNone",
    )
    assert code_of(created) == "NoError"
    item_id = item_id_of(created)

    (got,) = await c.get_item(item_id)
    assert [n.text for n in got.findall(f".//{_t('RequiredAttendees')}//{_t('EmailAddress')}")] == [
        "bob@example.net"
    ]
    assert [n.text for n in got.findall(f".//{_t('OptionalAttendees')}//{_t('EmailAddress')}")] == [
        "erin@example.org"
    ]
    assert queued(factory) == []  # saved, nobody told

    (sent,) = await c.update_item(
        item_id,
        {"item:Subject": "Planning (final)"},
        send_meeting_invitations_or_cancellations="SendOnlyToAll",
    )
    assert code_of(sent) == "NoError"
    assert sorted(a for envelope in envelopes(factory) for a in envelope) == [
        "bob@example.net",
        "erin@example.org",
    ]
    (invite, *_) = queued(factory)
    text = next(p for p in invite.walk() if p.get_content_type() == "text/calendar").get_content()
    assert "METHOD:REQUEST" in text and "SUMMARY:Planning (final)" in text


async def test_k28_an_update_without_a_send_keeps_the_guests_it_is_given(ews: Fixture) -> None:
    factory, client = ews
    c = make_client(client)
    (created,) = await c.create_calendar_meeting(
        "Solo",
        "2026-07-20T16:00:00Z",
        "2026-07-20T17:00:00Z",
        send_meeting_invitations="SendToNone",
    )
    item_id = item_id_of(created)
    guests = (
        '<t:SetItemField><t:FieldURI FieldURI="calendar:RequiredAttendees"/><t:CalendarItem>'
        "<t:RequiredAttendees><t:Attendee><t:Mailbox><t:EmailAddress>bob@example.net</t:EmailAddress>"
        "</t:Mailbox></t:Attendee></t:RequiredAttendees></t:CalendarItem></t:SetItemField>"
    )

    message = await update(c, item_id, guests, disposition=None)

    assert code_of(message) == "NoError"
    (got,) = await c.get_item(item_id)
    assert [n.text for n in got.findall(f".//{_t('RequiredAttendees')}//{_t('EmailAddress')}")] == [
        "bob@example.net"
    ]
    assert queued(factory) == []


# --------------------------------------------------------------------------- #
# The response objects -- ReplyToItem / ReplyAllToItem / ForwardItem / RemoveItem, the
# disposition, and the comment an AcceptItem carries
# --------------------------------------------------------------------------- #


def deliver_message(factory: sessionmaker[Session], message: EmailMessage) -> str:
    """Deliver ``message`` into alice's Inbox through the real path; its opaque ItemId."""
    from pyexchangeserver.delivery import deliver
    from pyexchangeserver.ews.items import encode_item_id

    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner.has(primary_address=OWNER)))
        assert mailbox is not None
        return encode_item_id(mailbox.id, deliver(session, mailbox, message.as_bytes()).mid)


def thread_root() -> EmailMessage:
    original = EmailMessage()
    original["From"] = "Bob Remote <bob@example.net>"
    original["To"] = f"{OWNER}, dan@example.net"
    original["Cc"] = "erin@example.org"
    original["Subject"] = "Budget review"
    original["Message-ID"] = "<budget-1@example.net>"
    original["References"] = "<earlier@example.net>"
    original.set_content("Please review the attached numbers.\nThanks, Bob")
    original.add_attachment(_PDF, maintype="application", subtype="pdf", filename="numbers.pdf")
    return original


async def respond(
    c: EwsClient,
    element: str,
    reference_id: str,
    inner: str = "",
    disposition: str | None = "SaveOnly",
    saved_folder: str | None = None,
) -> Element:
    folder = ""
    if saved_folder is not None:
        folder = f"<m:SavedItemFolderId>{c._folder_ref(saved_folder)}</m:SavedItemFolderId>"
    attr = f" MessageDisposition={quoteattr(disposition)}" if disposition is not None else ""
    response = await c.call(
        f"<m:CreateItem{attr}>{folder}<m:Items><t:{element}>{inner}"
        f"<t:ReferenceItemId Id={quoteattr(reference_id)}/></t:{element}></m:Items></m:CreateItem>"
    )
    (message,) = response.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}CreateItemResponseMessage")
    return message


async def test_k30_reply_to_item_saved_is_a_draft_answering_the_sender(ews: Fixture) -> None:
    factory, client = ews
    c = make_client(client)
    original_id = deliver_message(factory, thread_root())

    message = await respond(
        c,
        "ReplyToItem",
        original_id,
        '<t:NewBodyContent BodyType="Text">Looks good to me.</t:NewBodyContent>',
    )

    assert code_of(message) == "NoError"
    draft_id = item_id_of(message)
    assert folder_subjects(factory, SpecialFolder.DRAFTS) == ["RE: Budget review"]
    served = await mime_of(c, draft_id)
    assert served["To"] == "Bob Remote <bob@example.net>"
    assert served["Cc"] is None
    assert served["Subject"] == "RE: Budget review"
    assert served["In-Reply-To"] == "<budget-1@example.net>"
    assert served["References"] == "<earlier@example.net> <budget-1@example.net>"
    text = body_text(served)
    assert text.startswith("Looks good to me.")
    assert "-----Original Message-----" in text
    assert "From: Bob Remote <bob@example.net>" in text and "Subject: Budget review" in text
    assert "Please review the attached numbers." in text
    assert attachment_names(served) == []  # a reply does not carry the original's files
    assert queued(factory) == []  # SaveOnly sends nothing


def letter(*lines: str) -> bytes:
    """A mail given by its header lines, as they came."""
    return "\r\n".join(["Subject: Offer", *lines, "", "Is Monday fine?", ""]).encode()


def queued_bytes(factory: sessionmaker[Session]) -> bytes:
    """The one message queued for relay, as it is."""
    with session_scope(factory) as session:
        (row,) = session.scalars(select(OutboundMessage)).all()
        return bytes(row.mime_blob)


async def raw_mime_of(c: EwsClient, item_id: str) -> bytes:
    (got,) = await c.get_item(item_id, shape="IdOnly", include_mime=True)
    return base64.b64decode(got.findtext(f".//{_t('MimeContent')}") or "")


@pytest.mark.parametrize("element", ["ReplyToItem", "ReplyAllToItem"])
@pytest.mark.parametrize(
    "ident",
    [
        pytest.param(MICROSOFT_365_ID, id="Microsoft 365"),
        pytest.param(OUTLOOK_ID, id="desktop Outlook, two at signs"),
    ],
)
async def test_an_answer_names_the_very_id_of_the_message(
    ews: Fixture, element: str, ident: str
) -> None:
    """Compared as it stands in the bytes: an id in encoded words, or one that is cut short, reads
    well here and names nothing in the other person's mail program. The draft is asked too: a
    Mac that goes on with it takes the fields from its MIME."""
    factory, client = ews
    c = make_client(client)
    mail = letter(
        "From: Carol <carol@example.net>",
        f"To: {OWNER}, dan@example.net",
        f"Message-ID: {ident}",
        f"References: <first@example.net> {AMAZON_SES_ID}",
    )
    original_id = deliver_raw(factory, mail)

    draft = await respond(c, element, original_id)
    assert code_of(draft) == "NoError"
    sent = await respond(c, element, original_id, disposition="SendAndSaveCopy")
    assert code_of(sent) == "NoError"

    for raw in (await raw_mime_of(c, item_id_of(draft)), queued_bytes(factory)):
        assert raw_fields(raw, "In-Reply-To") == [ident]
        assert raw_fields(raw, "References") == [f"<first@example.net> {AMAZON_SES_ID} {ident}"]


async def test_the_threading_a_client_states_goes_out_as_it_states_it(ews: Fixture) -> None:
    """A message made from fields: t:References and t:InReplyTo, sent at once and as a draft that
    is changed and sent later (its MIME is composed again from the stored values)."""
    factory, client = ews
    c = make_client(client)
    fields = (
        f"<t:Subject>Re: Offer</t:Subject><t:ToRecipients>{mailboxes('bob@example.net')}"
        f"</t:ToRecipients><t:InReplyTo>{escape(MICROSOFT_365_ID)}</t:InReplyTo>"
        f"<t:References>{escape(f'{AMAZON_SES_ID} {MICROSOFT_365_ID}')}</t:References>"
    )

    async def create(disposition: str) -> Element:
        response = await c.call(
            f'<m:CreateItem MessageDisposition="{disposition}"><m:Items><t:Message>{fields}'
            "</t:Message></m:Items></m:CreateItem>"
        )
        (message,) = response.findall(f"{_m('ResponseMessages')}/{_m('CreateItemResponseMessage')}")
        assert code_of(message) == "NoError"
        return message

    def assert_threaded(raw: bytes) -> None:
        assert raw_fields(raw, "In-Reply-To") == [MICROSOFT_365_ID]
        assert raw_fields(raw, "References") == [f"{AMAZON_SES_ID} {MICROSOFT_365_ID}"]

    draft_id = item_id_of(await create("SaveOnly"))
    assert_threaded(await raw_mime_of(c, draft_id))
    await update(c, draft_id, subject_field("Re: Offer, once more"))
    assert_threaded(await raw_mime_of(c, draft_id))
    (sent,) = await c.send_item(draft_id)
    assert code_of(sent) == "NoError"
    assert_threaded(queued_bytes(factory))
    with session_scope(factory) as session:
        for row in session.scalars(select(OutboundMessage)):
            session.delete(row)
    await create("SendOnly")
    assert_threaded(queued_bytes(factory))


async def test_a_clients_draft_keeps_its_own_ids_when_it_is_edited(ews: Fixture) -> None:
    """The draft's MIME is the client's. Editing it over EWS composes it again, and what the
    fields do not say is taken over from it: the id of the draft, the threading, the id of a
    picture, and Outlook's Thread-Index, which grows with every answer."""
    factory, client = ews
    c = make_client(client)
    thread_index = base64.b64encode(bytes(range(62))).decode()  # the ninth message of a thread
    cid = f"{'picture-' * 10}1@example.com"
    mime = (
        f"From: {OWNER}\r\nTo: bob@example.net\r\nSubject: Re: Offer\r\n"
        f"Message-ID: {OUTLOOK_ID}\r\nIn-Reply-To: {MICROSOFT_365_ID}\r\n"
        f"References: {AMAZON_SES_ID}\r\n {MICROSOFT_365_ID}\r\nThread-Index: {thread_index}\r\n"
        'MIME-Version: 1.0\r\nContent-Type: multipart/related; boundary="R"\r\n\r\n'
        f'--R\r\nContent-Type: text/html\r\n\r\n<img src="cid:{cid}">\r\n--R\r\n'
        f"Content-Type: image/png\r\nContent-ID: <{cid}>\r\nContent-Disposition: inline\r\n"
        "Content-Transfer-Encoding: base64\r\n\r\niVBORw0KGgo=\r\n--R--\r\n"
    ).encode()
    draft_id = await save_draft(c, mime)

    await update(c, draft_id, subject_field("Re: Offer, once more"))
    (sent,) = await c.send_item(draft_id)
    assert code_of(sent) == "NoError"

    wire = queued_bytes(factory)
    assert b"once more" in wire
    assert raw_fields(wire, "Message-ID") == [OUTLOOK_ID]
    assert raw_fields(wire, "In-Reply-To") == [MICROSOFT_365_ID]
    assert raw_fields(wire, "References") == [f"{AMAZON_SES_ID} {MICROSOFT_365_ID}"]
    assert raw_fields(wire, "Thread-Index") == [thread_index]
    assert raw_part_fields(wire, "Content-ID") == [f"<{cid}>"]


@pytest.mark.parametrize("element", ["ReplyToItem", "ForwardItem"])
@pytest.mark.parametrize("new_text", ["Text", "HTML"])
async def test_the_lines_above_the_quoted_text_name_people_as_people_read_them(
    ews: Fixture, element: str, new_text: str
) -> None:
    """They held the names in the way of a header, ``=?utf-8?b?...?=`` for one with an accent. A
    line break in a name makes no line of its own."""
    factory, client = ews
    c = make_client(client)
    mail = letter(
        "From: =?utf-8?q?Zo=C3=AB_Doe?= <far@example.net>",
        f'To: {OWNER}, "Doe, Jane" <jane@example.net>',
        "Cc: =?utf-8?b?5p2O5piO?= <li@example.net>,",
        " =?utf-8?q?Eve=0D=0AFrom=3A_Ren=C3=A9?= <eve@example.net>",
        "Message-ID: <names@example.net>",
    )
    original_id = deliver_raw(factory, mail)

    message = await respond(
        c,
        element,
        original_id,
        f"<t:ToRecipients>{mailboxes('ann@example.net')}</t:ToRecipients>"
        f'<t:NewBodyContent BodyType="{new_text}">see</t:NewBodyContent>',
    )

    assert code_of(message) == "NoError"
    text = body_text(await mime_of(c, item_id_of(message)))
    shown = {
        "From": "Zoë Doe <far@example.net>",
        "To": f"{OWNER}; Doe, Jane <jane@example.net>",
        "Cc": "李明 <li@example.net>; Eve From: René <eve@example.net>",
    }
    for label, people in shown.items():
        line = (
            f"<b>{label}:</b> {escape(people)}<br>"
            if new_text == "HTML"
            else f"{label}: {people}\n"
        )
        assert line in text, label


async def test_k30_reply_all_to_item_answers_everyone_but_the_caller(ews: Fixture) -> None:
    factory, client = ews
    c = make_client(client)
    original_id = deliver_message(factory, thread_root())

    message = await respond(c, "ReplyAllToItem", original_id, disposition="SendAndSaveCopy")

    assert code_of(message) == "NoError"
    (wire,) = queued(factory)
    assert [a.addr_spec for a in wire["To"].addresses] == ["bob@example.net", "dan@example.net"]
    assert [a.addr_spec for a in wire["Cc"].addresses] == ["erin@example.org"]
    assert envelopes(factory) == [["bob@example.net", "dan@example.net", "erin@example.org"]]
    assert folder_subjects(factory, SpecialFolder.SENT) == ["RE: Budget review"]
    assert folder_subjects(factory, SpecialFolder.DRAFTS) == []


async def test_k30_a_reply_uses_the_reply_to_header_the_original_set(ews: Fixture) -> None:
    factory, client = ews
    c = make_client(client)
    original = thread_root()
    original["Reply-To"] = "list@example.org"
    original_id = deliver_message(factory, original)

    message = await respond(c, "ReplyToItem", original_id, disposition="SendOnly")

    assert code_of(message) == "NoError"
    assert envelopes(factory) == [["list@example.org"]]


async def test_k30_forward_item_carries_the_originals_attachments_and_names_its_recipients(
    ews: Fixture,
) -> None:
    factory, client = ews
    c = make_client(client)
    original_id = deliver_message(factory, thread_root())

    message = await respond(
        c,
        "ForwardItem",
        original_id,
        f"<t:ToRecipients>{mailboxes('fay@example.org')}</t:ToRecipients>"
        '<t:NewBodyContent BodyType="HTML">&lt;p&gt;FYI&lt;/p&gt;</t:NewBodyContent>',
        disposition="SendAndSaveCopy",
    )

    assert code_of(message) == "NoError"
    (wire,) = queued(factory)
    assert wire["To"] == "fay@example.org"
    assert wire["Subject"] == "FW: Budget review"
    assert wire["In-Reply-To"] is None  # a forward is not a reply
    assert attachment_names(wire) == [("numbers.pdf", _PDF)]
    html = wire.get_body(preferencelist=("html",))
    assert html is not None and "<p>FYI</p>" in html.get_content()
    assert "Please review the attached numbers." in html.get_content()
    assert envelopes(factory) == [["fay@example.org"]]


async def test_k30_a_forward_with_nobody_to_send_to_is_error_invalid_recipients(
    ews: Fixture,
) -> None:
    factory, client = ews
    c = make_client(client)
    original_id = deliver_message(factory, thread_root())

    sent = await respond(c, "ForwardItem", original_id, disposition="SendOnly")
    saved = await respond(c, "ForwardItem", original_id, disposition="SaveOnly")

    assert code_of(sent) == "ErrorInvalidRecipients"
    assert code_of(saved) == "NoError"  # a forward draft is waiting for its recipients
    assert queued(factory) == []


async def test_k30_body_is_the_whole_body_and_subject_and_recipients_are_the_clients(
    ews: Fixture,
) -> None:
    factory, client = ews
    c = make_client(client)
    original_id = deliver_message(factory, thread_root())

    message = await respond(
        c,
        "ReplyToItem",
        original_id,
        "<t:Subject>My own subject</t:Subject>"
        '<t:Body BodyType="Text">Only this.</t:Body>'
        f"<t:ToRecipients>{mailboxes('gus@example.org')}</t:ToRecipients>"
        f"<t:BccRecipients>{mailboxes('hal@example.org')}</t:BccRecipients>",
        disposition="SaveOnly",
    )

    assert code_of(message) == "NoError"
    served = await mime_of(c, item_id_of(message))
    assert served["Subject"] == "My own subject"
    assert body_text(served) == "Only this."
    assert served["To"] == "gus@example.org" and served["Bcc"] is None
    assert recipient_rows(factory, item_id_of(message))[RecipientType.BCC] == ["hal@example.org"]


async def test_k30_reply_references_that_are_not_messages_are_refused(ews: Fixture) -> None:
    factory, client = ews
    c = make_client(client)
    (event,) = await c.create_calendar_meeting(
        "Solo",
        "2026-07-20T16:00:00Z",
        "2026-07-20T17:00:00Z",
        send_meeting_invitations="SendToNone",
    )

    appointment = await respond(c, "ReplyToItem", item_id_of(event))
    missing = await respond(c, "ReplyToItem", "AAAA")

    assert code_of(appointment) == "ErrorInvalidReferenceItem"
    # "AAAA" is not an id of this server at all (this said ErrorItemNotFound, kept for a
    # well-formed id of something that is gone).
    assert code_of(missing) == "ErrorInvalidIdMalformed"
    assert folder_subjects(factory, SpecialFolder.DRAFTS) == []


async def test_k30_a_response_object_still_needs_its_message_disposition(ews: Fixture) -> None:
    factory, client = ews
    c = make_client(client)
    original_id = deliver_message(factory, thread_root())

    message = await respond(c, "ReplyToItem", original_id, disposition=None)

    assert code_of(message) == "ErrorMessageDispositionRequired"


async def test_k30_suppress_read_receipt_acknowledges_a_message(ews: Fixture) -> None:
    factory, client = ews
    c = make_client(client)
    original_id = deliver_message(factory, thread_root())

    ok = await respond(c, "SuppressReadReceipt", original_id, disposition=None)
    missing = await respond(c, "SuppressReadReceipt", "AAAA", disposition=None)

    assert code_of(ok) == "NoError"
    assert code_of(missing) == "ErrorInvalidIdMalformed"  # "AAAA" is not an id (was ItemNotFound)


def invite_email(uid: str = "uid-b7-1", *, method: str = "REQUEST", sequence: int = 0) -> bytes:
    from pyexchangeserver.content.imip import Party, build_meeting_email, build_vcalendar

    organizer = Party(email="carol@remote.example", name="Carol")
    alice = Party(email=OWNER, name="Alice")
    vcalendar = build_vcalendar(
        uid=uid,
        dtstamp="20260709T120000Z",
        dtstart="20260720T160000Z",
        dtend="20260720T170000Z",
        summary="Design review",
        organizer=organizer,
        attendees=[alice],
        method=method,
        sequence=sequence,
    )
    return build_meeting_email(
        organizer=organizer,
        attendees=[alice],
        subject="Design review" if method == "REQUEST" else "Canceled: Design review",
        vcalendar=vcalendar,
        method=method,
    )


def deliver_raw(factory: sessionmaker[Session], raw: bytes) -> str:
    from pyexchangeserver.delivery import deliver
    from pyexchangeserver.ews.items import encode_item_id

    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner.has(primary_address=OWNER)))
        assert mailbox is not None
        return encode_item_id(mailbox.id, deliver(session, mailbox, raw).mid)


def reply_calendar(factory: sessionmaker[Session]) -> tuple[str, str, str]:
    """The (iCalendar text, mail plain-text body, subject) of the one REPLY queued for relay."""
    (wire,) = queued(factory)
    part = next(p for p in wire.walk() if p.get_content_type() == "text/calendar")
    plain = next((p for p in wire.walk() if p.get_content_type() == "text/plain"), None)
    return part.get_content(), plain.get_content() if plain is not None else "", wire["Subject"]


async def test_k30_accept_item_body_is_the_replys_comment_and_the_mail_body(ews: Fixture) -> None:
    """Live on staging 2026-10-14: AcceptItem with a Body sent the REPLY with NO COMMENT and the
    plain body "Meeting request: Accepted: ..."."""
    factory, client = ews
    c = make_client(client)
    request_id = deliver_raw(factory, invite_email())

    message = await respond(
        c,
        "AcceptItem",
        request_id,
        '<t:Body BodyType="Text">Looking forward to it.</t:Body>',
        disposition="SendAndSaveCopy",
    )

    assert code_of(message) == "NoError"
    ical, plain, subject = reply_calendar(factory)
    assert "METHOD:REPLY" in ical and "PARTSTAT=ACCEPTED" in ical
    assert "COMMENT:Looking forward to it." in ical
    assert "DESCRIPTION:Looking forward to it." in ical
    # the mail's words: worded for the answer, the attendee's own text at the end (it was
    # the one line "Meeting request: Accepted: ...", then only the comment)
    assert "has accepted this meeting." in plain
    assert plain.rstrip().endswith("Looking forward to it.")
    assert "Meeting request:" not in plain
    assert subject == "Accepted: Design review"


async def test_k30_a_html_comment_is_sent_as_the_text_it_renders_to(ews: Fixture) -> None:
    factory, client = ews
    c = make_client(client)
    request_id = deliver_raw(factory, invite_email())

    await respond(
        c,
        "DeclineItem",
        request_id,
        '<t:Body BodyType="HTML">&lt;p&gt;Sorry, &lt;b&gt;clash&lt;/b&gt;.&lt;/p&gt;</t:Body>',
        disposition="SendOnly",
    )

    ical, plain, _ = reply_calendar(factory)
    assert "PARTSTAT=DECLINED" in ical and "COMMENT:Sorry\\, clash." in ical
    assert "has declined this meeting." in plain
    assert plain.rstrip().endswith("Sorry, clash.")
    assert folder_subjects(factory, SpecialFolder.SENT) == []  # SendOnly keeps no copy


async def test_k30_send_and_save_copy_files_the_reply_in_sent_items(ews: Fixture) -> None:
    factory, client = ews
    c = make_client(client)
    request_id = deliver_raw(factory, invite_email())

    message = await respond(c, "AcceptItem", request_id, disposition="SendAndSaveCopy")

    assert code_of(message) == "NoError"
    assert folder_subjects(factory, SpecialFolder.SENT) == ["Accepted: Design review"]
    assert len(queued(factory)) == 1


async def test_k30_save_only_keeps_the_reply_from_the_organizer_but_records_the_answer(
    ews: Fixture,
) -> None:
    """MessageDisposition=SaveOnly still sent the REPLY."""
    factory, client = ews
    c = make_client(client)
    request_id = deliver_raw(factory, invite_email())

    message = await respond(
        c,
        "AcceptItem",
        request_id,
        '<t:Body BodyType="Text">Not yet sent.</t:Body>',
        disposition="SaveOnly",
    )

    assert code_of(message) == "NoError"
    assert queued(factory) == []  # nothing left for the organizer
    assert folder_subjects(factory, SpecialFolder.DRAFTS) == ["Accepted: Design review"]
    assert folder_subjects(factory, SpecialFolder.INBOX) == []  # the answer retired the request
    assert item_id_of(message)  # the materialised appointment is still answered with


async def test_k30_remove_item_clears_a_received_cancellation(ews: Fixture) -> None:
    factory, client = ews
    c = make_client(client)
    deliver_raw(factory, invite_email())
    cancel_id = deliver_raw(factory, invite_email(method="CANCEL", sequence=1))
    assert folder_subjects(factory, SpecialFolder.CALENDAR) == ["Canceled: Design review"]

    message = await respond(c, "RemoveItem", cancel_id, disposition=None)

    assert code_of(message) == "NoError"
    assert folder_subjects(factory, SpecialFolder.CALENDAR) == []  # off the calendar ...
    deleted = folder_subjects(factory, SpecialFolder.DELETED)
    assert "Canceled: Design review" in deleted  # ... into Deleted Items, recoverable
    assert "Canceled: Design review" not in folder_subjects(factory, SpecialFolder.INBOX)


async def test_k30_remove_item_of_something_else_is_error_invalid_item(ews: Fixture) -> None:
    factory, client = ews
    c = make_client(client)
    original_id = deliver_message(factory, thread_root())

    message = await respond(c, "RemoveItem", original_id, disposition=None)

    assert code_of(message) == "ErrorInvalidItemForOperationRemoveItem"


async def test_k30_cancel_calendar_item_files_the_cancellation_copy_for_send_and_save_copy(
    ews: Fixture,
) -> None:
    factory, client = ews
    c = make_client(client)
    (created,) = await c.create_calendar_meeting(
        "Offsite",
        "2026-07-20T16:00:00Z",
        "2026-07-20T17:00:00Z",
        required=["bob@example.net"],
        send_meeting_invitations="SendOnlyToAll",
    )

    cancelled = await respond(
        c, "CancelCalendarItem", item_id_of(created), disposition="SendAndSaveCopy"
    )

    assert code_of(cancelled) == "NoError"
    assert folder_subjects(factory, SpecialFolder.SENT) == ["Canceled: Offsite"]


async def test_k30_cancel_calendar_item_save_only_is_refused_not_sent(ews: Fixture) -> None:
    """SaveOnly used to cancel the meeting and mail every attendee anyway."""
    factory, client = ews
    c = make_client(client)
    (created,) = await c.create_calendar_meeting(
        "Offsite",
        "2026-07-20T16:00:00Z",
        "2026-07-20T17:00:00Z",
        required=["bob@example.net"],
        send_meeting_invitations="SendOnlyToAll",
    )
    before = len(queued(factory))

    cancelled = await respond(c, "CancelCalendarItem", item_id_of(created), disposition="SaveOnly")

    assert cancelled.get("ResponseClass") == "Error"
    assert len(queued(factory)) == before  # no CANCEL went out


async def test_k30_a_forward_to_the_callers_own_address_keeps_it(ews: Fixture) -> None:
    """Only what a reply IMPLIES leaves the caller out; what the client lists is taken as listed."""
    factory, client = ews
    c = make_client(client)
    original_id = deliver_message(factory, thread_root())

    message = await respond(
        c,
        "ForwardItem",
        original_id,
        f"<t:ToRecipients>{mailboxes(OWNER)}</t:ToRecipients>",
        disposition="SendOnly",
    )

    assert code_of(message) == "NoError"
    assert envelopes(factory) == [[]]  # a local recipient: delivered, nothing left to relay
    assert folder_subjects(factory, SpecialFolder.INBOX).count("FW: Budget review") == 1


# --------------------------------------------------------------------------- #
# Edges of the rewrite
# --------------------------------------------------------------------------- #


async def test_a_line_break_in_an_edited_subject_cannot_fault_or_forge_a_header(
    ews: Fixture,
) -> None:
    factory, client = ews
    c = make_client(client)
    draft_id = await save_draft(c, draft_mime())

    message = await update(c, draft_id, subject_field("Lunch\r\nBcc: mallory@evil.example"))

    assert code_of(message) == "NoError"
    served = await mime_of(c, draft_id)
    assert served["Bcc"] is None
    assert "mallory@evil.example" in served["Subject"]  # one header line, harmless text
    await c.send_item(draft_id)
    assert envelopes(factory) == [["bob@example.net"]]


async def test_editing_a_received_message_never_rewrites_its_stored_mime(ews: Fixture) -> None:
    """Only a draft is its rows: a received message's bytes are what arrived."""
    factory, client = ews
    c = make_client(client)
    original_id = deliver_message(factory, thread_root())
    before = (await mime_of(c, original_id)).as_bytes()

    message = await update(c, original_id, subject_field("Renamed by the user"))

    assert code_of(message) == "NoError"
    (got,) = await c.get_item(original_id)
    assert got.findtext(f".//{_t('Subject')}") == "Renamed by the user"
    assert (await mime_of(c, original_id)).as_bytes() == before


# --------------------------------------------------------------------------- #
# Apple Mail 844's own path (capture E1, 2026-10-14) must not move
# --------------------------------------------------------------------------- #


async def test_mail_844_draft_and_send_flow_is_unchanged(ews: Fixture) -> None:
    """Mail never uses UpdateItem or CreateAttachment on a draft. Each save is CreateItem SaveOnly
    (full MimeContent) + DeleteItem HardDelete of the previous version; Send is DeleteItem of the
    last draft + CreateItem SendOnly (MimeContent) + CreateItem SaveOnly of the same MIME into
    Sent Items. Everything on that path is byte-exact and still accepted."""
    factory, client = ews
    c = make_client(client)
    apple = {
        "X-Uniform-Type-Identifier": "com.apple.mail-draft",
        "X-Universally-Unique-Identifier": "8D2B6C0E-0000-4000-8000-000000000002",
        "Bcc": "Dave <dave@example.org>",
    }
    # v1 is saved with nobody to send to yet: a draft is a draft.
    first = await save_draft(c, draft_mime(subject="Plans", to="", extra=apple))
    second_mime = draft_mime(subject="Plans v2", extra=apple)
    second = await save_draft(c, second_mime)
    (gone,) = await c.delete_item(
        first, delete_type="HardDelete", send_meeting_cancellations="SendToNone"
    )
    assert code_of(gone) == "NoError"
    assert folder_subjects(factory, SpecialFolder.DRAFTS) == ["Plans v2"]

    # Send: the last draft goes, the message is sent, and the same MIME is filed in Sent Items.
    await c.delete_item(second, delete_type="HardDelete", send_meeting_cancellations="SendToNone")
    (sent,) = await c.create_item("SendOnly", mime=second_mime)
    assert code_of(sent) == "NoError"
    (filed,) = await c.create_item("SaveOnly", mime=second_mime, saved_folder="sentitems")
    assert code_of(filed) == "NoError"

    (wire,) = queued(factory)
    assert wire["Bcc"] is None and wire["Subject"] == "Plans v2"
    assert wire["X-Universally-Unique-Identifier"] == "8D2B6C0E-0000-4000-8000-000000000002"
    assert envelopes(factory) == [["bob@example.net", "dave@example.org"]]
    assert folder_subjects(factory, SpecialFolder.DRAFTS) == []
    assert folder_subjects(factory, SpecialFolder.SENT) == ["Plans v2"]
    copy_id = item_id_of(filed)
    (got,) = await c.get_item(copy_id, shape="IdOnly", include_mime=True)
    node = got.find(f".//{_t('MimeContent')}")
    assert node is not None and base64.b64decode(node.text or "") == second_mime  # byte-exact
