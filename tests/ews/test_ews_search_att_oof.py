"""End-to-end EWS tests for the SearchAtt + OofSend milestone.

Covers attachments (GetItem t:Attachments metadata, Get/Create/DeleteAttachment),
FindItem paging, ResolveNames, the OOF round-trip, SendItem submission,
MarkAllItemsAsRead, and MarkAsJunk. Driven by the Layer-2 synthetic EwsClient
over an in-process aiohttp server (real SOAP envelopes, Basic auth, body-name
dispatch), following the other test_ews_*.py suites. Messages are seeded
through the real delivery path; the contact through the store data-class
property bag exactly as an EAS Sync Add would leave it.
"""

from __future__ import annotations

import base64
import json
from collections.abc import AsyncIterator
from email import message_from_bytes
from email.message import EmailMessage
from email.policy import default as default_policy
from pathlib import Path
from typing import Any
from xml.etree.ElementTree import Element

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.delivery import deliver
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.fieldmaps import PT_UNICODE
from pyexchangeserver.ews.folders import decode_change_key
from pyexchangeserver.ews.items import decode_item_id, encode_item_id
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    Attachment,
    Folder,
    Item,
    ItemProperty,
    Mailbox,
    OofReplyLog,
    OofSettings,
    OutboundMessage,
    OutboundState,
    SpecialFolder,
    create_db_engine,
    create_item,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

Fixture = tuple[sessionmaker[Session], TestClient]

_PDF_BYTES = b"%PDF-1.4 not really a pdf, but stable bytes\n"


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'ews.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw", display_name="Alice Example")
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _make_client(client: TestClient) -> EwsClient:
    return EwsClient(client, username="alice@example.com", password="pw")


def _m(local: str) -> str:
    return f"{{{NS_M}}}{local}"


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


def _response_code(message: Element) -> str:
    code = message.find(_m("ResponseCode"))
    assert code is not None and code.text is not None
    return code.text


def _single_item(message: Element) -> Element:
    """The single ``t:*`` item child of a response message's ``m:Items``."""
    items = message.find(_m("Items"))
    assert items is not None, "missing <m:Items>"
    item = next(iter(items), None)
    assert item is not None, "<m:Items> is empty"
    return item


def _item_id_attrs(item: Element) -> tuple[str, str]:
    """The ``(Id, ChangeKey)`` of an item element's ``t:ItemId``."""
    item_id = item.find(_t("ItemId"))
    assert item_id is not None, "missing <t:ItemId>"
    opaque = item_id.get("Id")
    change_key = item_id.get("ChangeKey")
    assert opaque and change_key
    return opaque, change_key


def _text(parent: Element, tag: str) -> str:
    node = parent.find(tag)
    assert node is not None and node.text is not None, f"missing <{tag}>"
    return node.text


def _find(parent: Element, tag: str) -> Element:
    node = parent.find(tag)
    assert node is not None, f"missing <{tag}>"
    return node


def _change_number(change_key: str) -> int:
    number = decode_change_key(change_key)
    assert number is not None
    return number


def _message(subject: str, body: str, *, attachment: bytes | None = None) -> bytes:
    msg = EmailMessage()
    msg["From"] = "Bob Sender <bob@example.net>"
    msg["To"] = "Alice Example <alice@example.com>"
    msg["Subject"] = subject
    msg["Message-ID"] = f"<{subject}@example.net>"
    msg.set_content(body)
    if attachment is not None:
        msg.add_attachment(attachment, maintype="application", subtype="pdf", filename="report.pdf")
    return msg.as_bytes()


def _deliver(factory: sessionmaker[Session], raw: bytes) -> str:
    """Deliver ``raw`` into the inbox; return the item's opaque ItemId Id."""
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        item = deliver(session, mailbox, raw)
        return encode_item_id(mailbox.id, item.mid)


def _db_item(session: Session, item_id: str) -> Item:
    """The store row behind an opaque ItemId Id."""
    decoded = decode_item_id(item_id)
    assert decoded is not None
    item = session.scalar(select(Item).where(Item.mailbox_id == decoded[0], Item.mid == decoded[1]))
    assert item is not None
    return item


def _item_folder_role(factory: sessionmaker[Session], item_id: str) -> str | None:
    """The special role of the folder currently holding the item."""
    with session_scope(factory) as session:
        item = _db_item(session, item_id)
        folder = session.scalar(select(Folder).where(Folder.id == item.folder_id))
        assert folder is not None
        return folder.special_role


def _seed_contact(factory: sessionmaker[Session], subject: str, props: dict[str, str]) -> None:
    """Create a Contacts-folder item with a stored EAS property bag."""
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        folder = session.scalar(
            select(Folder).where(
                Folder.mailbox_id == mailbox.id,
                Folder.special_role == SpecialFolder.CONTACTS.value,
            )
        )
        assert folder is not None
        create_item(
            session,
            folder=folder,
            message_class="IPM.Contact",
            subject=subject,
            properties=[
                ItemProperty(prop_key=key, prop_type=PT_UNICODE, value_text=value)
                for key, value in props.items()
            ],
        )


# --------------------------------------------------------------------------- #
# GetItem t:Attachments metadata + GetAttachment
# --------------------------------------------------------------------------- #


async def test_get_item_default_emits_attachment_metadata(ews: Fixture) -> None:
    factory, client = ews
    item_id = _deliver(factory, _message("With file", "see attached", attachment=_PDF_BYTES))
    ews_client = _make_client(client)

    (message,) = await ews_client.get_item(item_id)
    assert message.get("ResponseClass") == "Success"
    item = _single_item(message)
    assert _text(item, _t("HasAttachments")) == "true"
    attachments = _find(item, _t("Attachments"))
    (file_attachment,) = list(attachments)
    assert file_attachment.tag == _t("FileAttachment")
    attachment_id = _find(file_attachment, _t("AttachmentId"))
    assert attachment_id.get("Id")
    assert _text(file_attachment, _t("Name")) == "report.pdf"
    assert _text(file_attachment, _t("ContentType")) == "application/pdf"
    assert _text(file_attachment, _t("Size")) == str(len(_PDF_BYTES))
    # Metadata only — the bytes are GetAttachment's job.
    assert file_attachment.find(_t("Content")) is None

    # IdOnly stops after the ItemId: no t:Attachments block.
    (id_only,) = await ews_client.get_item(item_id, shape="IdOnly")
    assert _single_item(id_only).find(_t("Attachments")) is None


async def test_get_attachment_returns_stored_bytes(ews: Fixture) -> None:
    factory, client = ews
    item_id = _deliver(factory, _message("Fetch me", "with payload", attachment=_PDF_BYTES))
    ews_client = _make_client(client)

    (fetched,) = await ews_client.get_item(item_id)
    metadata = _find(_find(_single_item(fetched), _t("Attachments")), _t("FileAttachment"))
    attachment_id = _find(metadata, _t("AttachmentId")).get("Id")
    assert attachment_id

    good, bad = await ews_client.get_attachment(attachment_id, "!!!not-an-id!!!")
    assert good.get("ResponseClass") == "Success"
    assert _response_code(good) == "NoError"
    served = _find(_find(good, _m("Attachments")), _t("FileAttachment"))
    assert _find(served, _t("AttachmentId")).get("Id") == attachment_id
    assert _text(served, _t("Name")) == "report.pdf"
    assert base64.b64decode(_text(served, _t("Content"))) == _PDF_BYTES

    assert bad.get("ResponseClass") == "Error"
    assert _response_code(bad) == "ErrorInvalidAttachmentId"
    # AttachmentInfoResponseMessageType requires <m:Attachments> even on error, so
    # the empty element must be present or the response fails XSD validation (#24).
    assert bad.find(_m("Attachments")) is not None


# --------------------------------------------------------------------------- #
# CreateAttachment / DeleteAttachment
# --------------------------------------------------------------------------- #


async def test_create_attachment_errors_still_carry_the_required_attachments_element(
    ews: Fixture,
) -> None:
    """AttachmentInfoResponseMessageType requires m:Attachments even on error (GetAttachment
    already emits it empty); the suite's XSD validation of every response depends on it."""
    factory, client = ews
    item_id = _deliver(factory, _message("Target", "body"))
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        missing_id = encode_item_id(mailbox.id, 999_999)
    ews_client = _make_client(client)

    (not_found,) = await ews_client.create_attachment(missing_id, "a.txt", "text/plain", b"x")
    assert not_found.get("ResponseClass") == "Error"
    assert _response_code(not_found) == "ErrorItemNotFound"
    assert len(_find(not_found, _m("Attachments"))) == 0

    body = (
        "<m:CreateAttachment>"
        f'<m:ParentItemId Id="{item_id}"/>'
        "<m:Attachments><t:ItemAttachment><t:Name>nested</t:Name></t:ItemAttachment>"
        "</m:Attachments></m:CreateAttachment>"
    )
    (unsupported,) = [
        m
        for m in (await ews_client.call(body)).iter()
        if m.tag == _m("CreateAttachmentResponseMessage")
    ]
    # [MS-OXWSATT] R78002: an ItemAttachment with none of its item children.
    assert _response_code(unsupported) == "ErrorMissingItemForCreateItemAttachment"
    assert len(_find(unsupported, _m("Attachments"))) == 0


async def test_create_and_delete_attachment_bump_parent_change_key(ews: Fixture) -> None:
    factory, client = ews
    item_id = _deliver(factory, _message("Bare", "no attachments yet"))
    ews_client = _make_client(client)
    (before,) = await ews_client.get_item(item_id, shape="IdOnly")
    key_before = _change_number(_item_id_attrs(_single_item(before))[1])

    # Create: the response's AttachmentId carries the parent's new ChangeKey.
    (created,) = await ews_client.create_attachment(item_id, "notes.txt", "text/plain", b"hello")
    assert created.get("ResponseClass") == "Success"
    assert _response_code(created) == "NoError"
    created_id_el = _find(
        _find(_find(created, _m("Attachments")), _t("FileAttachment")), _t("AttachmentId")
    )
    attachment_id = created_id_el.get("Id")
    assert attachment_id
    assert created_id_el.get("RootItemId") == item_id
    root_key = created_id_el.get("RootItemChangeKey")
    assert root_key is not None
    key_after_create = _change_number(root_key)
    assert key_after_create > key_before

    # GetItem now shows the new attachment's metadata.
    (fetched,) = await ews_client.get_item(item_id)
    shown = _find(_find(_single_item(fetched), _t("Attachments")), _t("FileAttachment"))
    assert _find(shown, _t("AttachmentId")).get("Id") == attachment_id
    assert _text(shown, _t("Name")) == "notes.txt"

    # Delete: m:RootItemId returns the parent's again-bumped ChangeKey.
    (deleted,) = await ews_client.delete_attachment(attachment_id)
    assert deleted.get("ResponseClass") == "Success"
    assert _response_code(deleted) == "NoError"
    root = _find(deleted, _m("RootItemId"))
    assert root.get("RootItemId") == item_id
    delete_key = root.get("RootItemChangeKey")
    assert delete_key is not None
    assert _change_number(delete_key) > key_after_create

    (after,) = await ews_client.get_item(item_id)
    final = _single_item(after)
    assert final.find(_t("Attachments")) is None
    assert _text(final, _t("HasAttachments")) == "false"


async def test_create_attachment_content_location_round_trips_through_get(ews: Fixture) -> None:
    """[MS-OXWSATT] S01_TC01 R64: ContentLocation survives CreateAttachment -> GetAttachment."""
    factory, client = ews
    item_id = _deliver(factory, _message("Bare", "no attachments yet"))
    ews_client = _make_client(client)

    location = "http://www.contoso.com/xyz.abc"
    (created,) = await ews_client.create_attachment(
        item_id,
        "attach.jpg",
        "image/jpeg",
        b"\xff\xd8\xff\xe0jpegbytes",
        content_id="cid-42",
        content_location=location,
    )
    assert _response_code(created) == "NoError"
    attachment_id = _find(
        _find(_find(created, _m("Attachments")), _t("FileAttachment")), _t("AttachmentId")
    ).get("Id")
    assert attachment_id

    # GetAttachment echoes ContentLocation (and ContentId/ContentType).
    (served,) = await ews_client.get_attachment(attachment_id)
    file_attachment = _find(_find(served, _m("Attachments")), _t("FileAttachment"))
    assert _text(file_attachment, _t("Name")) == "attach.jpg"
    assert _text(file_attachment, _t("ContentType")) == "image/jpeg"
    assert _text(file_attachment, _t("ContentId")) == "cid-42"
    assert _text(file_attachment, _t("ContentLocation")) == location

    # The GetItem t:Attachments metadata block carries it too.
    (fetched,) = await ews_client.get_item(item_id)
    metadata = _find(_find(_single_item(fetched), _t("Attachments")), _t("FileAttachment"))
    assert _text(metadata, _t("ContentLocation")) == location


# --------------------------------------------------------------------------- #
# FindItem
# --------------------------------------------------------------------------- #


async def test_find_item_returns_inbox_items_and_pages(ews: Fixture) -> None:
    factory, client = ews
    for index in range(3):
        _deliver(factory, _message(f"Find {index}", "in the inbox"))
    ews_client = _make_client(client)

    # No view: one page holding everything (a folder of up to 1,000 items; see FIND_COUNT_LIMIT).
    (message,) = await ews_client.find_item("inbox")
    assert message.get("ResponseClass") == "Success"
    assert _response_code(message) == "NoError"
    root = _find(message, _m("RootFolder"))
    assert root.get("TotalItemsInView") == "3"
    assert root.get("IncludesLastItemInRange") == "true"
    items = list(_find(root, _t("Items")))
    # (newest first: the folder is listed the way Exchange lists it)
    assert [_text(it, _t("Subject")) for it in items] == ["Find 2", "Find 1", "Find 0"]

    # MaxEntriesReturned=1 pages: first page is not the last, final page is.
    (first_page,) = await ews_client.find_item("inbox", max_entries=1)
    first_root = _find(first_page, _m("RootFolder"))
    assert first_root.get("TotalItemsInView") == "3"
    assert first_root.get("IncludesLastItemInRange") == "false"
    assert len(list(_find(first_root, _t("Items")))) == 1

    (last_page,) = await ews_client.find_item("inbox", max_entries=1, offset=2)
    last_root = _find(last_page, _m("RootFolder"))
    assert last_root.get("IncludesLastItemInRange") == "true"
    assert len(list(_find(last_root, _t("Items")))) == 1


# --------------------------------------------------------------------------- #
# ResolveNames
# --------------------------------------------------------------------------- #


async def test_resolve_names_matches_contact_and_user(ews: Fixture) -> None:
    factory, client = ews
    _seed_contact(
        factory,
        "Ada Lovelace",
        {
            "eas:Contacts:FileAs": "Lovelace, Ada",
            "eas:Contacts:FirstName": "Ada",
            "eas:Contacts:LastName": "Lovelace",
            "eas:Contacts:Email1Address": "ada@example.org",
        },
    )
    ews_client = _make_client(client)

    # Substring of a Contacts-folder item.
    (message,) = await ews_client.resolve_names("ada")
    assert message.get("ResponseClass") == "Success"
    assert _response_code(message) == "NoError"
    resolution_set = _find(message, _m("ResolutionSet"))
    assert resolution_set.get("TotalItemsInView") == "1"
    mailbox = _find(_find(resolution_set, _t("Resolution")), _t("Mailbox"))
    assert _text(mailbox, _t("EmailAddress")) == "ada@example.org"
    assert _text(mailbox, _t("Name")) == "Lovelace, Ada"

    # Substring of an active user (the GAL side).
    (gal,) = await ews_client.resolve_names("alice")
    gal_mailbox = _find(_find(_find(gal, _m("ResolutionSet")), _t("Resolution")), _t("Mailbox"))
    assert _text(gal_mailbox, _t("EmailAddress")) == "alice@example.com"
    assert _text(gal_mailbox, _t("Name")) == "Alice Example"


async def test_resolve_names_no_match_is_warning(ews: Fixture) -> None:
    _, client = ews
    (message,) = await _make_client(client).resolve_names("zzz-no-such-name")
    assert message.get("ResponseClass") == "Warning"
    assert _response_code(message) == "ErrorNameResolutionNoResults"
    resolution_set = _find(message, _m("ResolutionSet"))
    assert resolution_set.get("TotalItemsInView") == "0"
    assert list(resolution_set) == []


async def test_resolve_names_gal_hits_unchanged_post_hoist(ews: Fixture) -> None:
    """Delegation proof: _gal_hits is now a thin delegate to
    store.search.gal_hits — active users still resolve in id order and inactive
    users stay excluded, exactly as before the hoist."""
    factory, client = ews
    with session_scope(factory) as session:
        create_user(session, "zeta@example.org", "pw", display_name="Hoist Proof Active")
        gone = create_user(session, "gone@example.org", "pw", display_name="Hoist Proof Gone")
        gone.is_active = False
    (message,) = await _make_client(client).resolve_names("hoist proof")
    assert message.get("ResponseClass") == "Success"
    assert _response_code(message) == "NoError"
    resolution_set = _find(message, _m("ResolutionSet"))
    assert resolution_set.get("TotalItemsInView") == "1"
    mailbox = _find(_find(resolution_set, _t("Resolution")), _t("Mailbox"))
    assert _text(mailbox, _t("EmailAddress")) == "zeta@example.org"
    assert _text(mailbox, _t("Name")) == "Hoist Proof Active"


async def test_resolvenames_default_is_mailbox_only(ews: Fixture) -> None:
    """ReturnFullContactData absent/false stays byte-identical
    to the earlier behavior — a t:Mailbox-only Resolution, no t:Contact."""
    factory, client = ews
    _seed_contact(
        factory,
        "Full Default Contact",
        {
            "eas:Contacts:FileAs": "Default, Full",
            "eas:Contacts:FirstName": "Full",
            "eas:Contacts:LastName": "Default",
            "eas:Contacts:Email1Address": "full-default@example.org",
        },
    )
    ews_client = _make_client(client)

    # Flag omitted entirely.
    (message,) = await ews_client.resolve_names("full-default")
    resolution = _find(_find(message, _m("ResolutionSet")), _t("Resolution"))
    assert resolution.find(_t("Mailbox")) is not None
    assert resolution.find(_t("Contact")) is None

    # Flag explicitly false.
    (explicit,) = await ews_client.resolve_names("full-default", return_full_contact_data=False)
    resolution = _find(_find(explicit, _m("ResolutionSet")), _t("Resolution"))
    assert resolution.find(_t("Mailbox")) is not None
    assert resolution.find(_t("Contact")) is None


async def test_resolvenames_full_contact_data_contact_hit(ews: Fixture) -> None:
    """ReturnFullContactData=true on a Contacts-folder hit emits
    a sibling t:Contact built from the stored fields only."""
    factory, client = ews
    _seed_contact(
        factory,
        "Ada Lovelace",
        {
            "eas:Contacts:FileAs": "Lovelace, Ada",
            "eas:Contacts:FirstName": "Ada",
            "eas:Contacts:LastName": "Lovelace",
            "eas:Contacts:CompanyName": "Analytical Engines Ltd",
            "eas:Contacts:Email1Address": "ada@example.org",
        },
    )
    ews_client = _make_client(client)

    (message,) = await ews_client.resolve_names("ada", return_full_contact_data=True)
    resolution = _find(_find(message, _m("ResolutionSet")), _t("Resolution"))
    assert resolution.find(_t("Mailbox")) is not None
    contact = _find(resolution, _t("Contact"))
    assert _text(contact, _t("FileAs")) == "Lovelace, Ada"
    assert _text(contact, _t("GivenName")) == "Ada"
    assert _text(contact, _t("Surname")) == "Lovelace"
    assert _text(contact, _t("CompanyName")) == "Analytical Engines Ltd"
    entry = _find(_find(contact, _t("EmailAddresses")), _t("Entry"))
    assert entry.get("Key") == "EmailAddress1"
    assert entry.text == "ada@example.org"
    # Never fabricated: no HasPicture for a photo-less contact.
    assert contact.find(_t("HasPicture")) is None


async def test_resolvenames_full_contact_data_gal_hit(ews: Fixture) -> None:
    """ReturnFullContactData=true on a GAL-user hit emits the
    thin 5-field t:Contact (DisplayName/GivenName/Nickname/EmailAddresses/
    Surname) built from the real User columns only — nothing fabricated."""
    factory, client = ews
    with session_scope(factory) as session:
        create_user(
            session,
            "grace@example.org",
            "pw",
            display_name="Grace Hopper",
            given_name="Grace",
            surname="Hopper",
            alias="amazing.grace",
        )
    ews_client = _make_client(client)

    (message,) = await ews_client.resolve_names("grace", return_full_contact_data=True)
    resolution = _find(_find(message, _m("ResolutionSet")), _t("Resolution"))
    contact = _find(resolution, _t("Contact"))
    assert _text(contact, _t("DisplayName")) == "Grace Hopper"
    assert _text(contact, _t("GivenName")) == "Grace"
    assert _text(contact, _t("Nickname")) == "amazing.grace"
    assert _text(contact, _t("Surname")) == "Hopper"
    entry = _find(_find(contact, _t("EmailAddresses")), _t("Entry"))
    assert entry.get("Key") == "EmailAddress1"
    assert entry.text == "grace@example.org"
    # No fabricated ContactItemType breadth beyond the 5 real columns.
    assert contact.find(_t("FileAs")) is None
    assert contact.find(_t("CompanyName")) is None
    assert contact.find(_t("HasPicture")) is None


async def test_resolvenames_caps_at_100(ews: Fixture) -> None:
    """More than 100 matches truncate the ResolutionSet to 100 hits and
    flip IncludesLastItemInRange to false; TotalItemsInView still reports the
    true (uncapped) match count."""
    factory, client = ews
    with session_scope(factory) as session:
        for i in range(105):
            create_user(
                session, f"cap-user-{i:03d}@example.org", "pw", display_name=f"Cap User {i:03d}"
            )

    (message,) = await _make_client(client).resolve_names("cap-user-")
    resolution_set = _find(message, _m("ResolutionSet"))
    assert resolution_set.get("TotalItemsInView") == "105"
    assert resolution_set.get("IncludesLastItemInRange") == "false"
    assert len(list(resolution_set)) == 100


# --------------------------------------------------------------------------- #
# OOF round-trip
# --------------------------------------------------------------------------- #


async def test_set_then_get_user_oof_settings_round_trips(ews: Fixture) -> None:
    _, client = ews
    ews_client = _make_client(client)

    set_response = await ews_client.set_user_oof(
        "alice@example.com", "Enabled", internal_reply="Gone fishing"
    )
    assert set_response.tag == _m("SetUserOofSettingsResponse")
    set_message = _find(set_response, _m("ResponseMessage"))
    assert set_message.get("ResponseClass") == "Success"
    assert _response_code(set_message) == "NoError"

    get_response = await ews_client.get_user_oof()
    get_message = _find(get_response, _m("ResponseMessage"))
    assert get_message.get("ResponseClass") == "Success"
    # t:OofSettings is a TYPES-namespace element ([MS-OXWOOF] 7.2 `ref="t:OofSettings"`, and its
    # example 4.2); this used to look for m:OofSettings, which is what the server wrongly wrote.
    settings = _find(get_response, _t("OofSettings"))
    assert get_response.find(_m("OofSettings")) is None
    assert _text(settings, _t("OofState")) == "Enabled"
    internal = _find(settings, _t("InternalReply"))
    assert _text(internal, _t("Message")) == "Gone fishing"
    assert _text(get_response, _m("AllowExternalOof")) == "All"


def _oof_activation_id(factory: sessionmaker[Session]) -> int:
    with session_scope(factory) as session:
        settings = session.scalar(select(OofSettings))
        assert settings is not None
        return settings.activation_id


async def test_set_user_oof_enable_bumps_activation_id(ews: Fixture) -> None:
    """SetUserOofSettings Disabled -> Enabled bumps the activation_id."""
    factory, client = ews
    c = _make_client(client)
    await c.set_user_oof("alice@example.com", "Enabled")
    assert _oof_activation_id(factory) == 1


async def test_set_user_oof_editing_reply_while_enabled_does_not_bump(ews: Fixture) -> None:
    """Editing the reply text while already enabled must NOT bump the activation_id."""
    factory, client = ews
    c = _make_client(client)
    await c.set_user_oof("alice@example.com", "Enabled", internal_reply="first")
    assert _oof_activation_id(factory) == 1
    await c.set_user_oof("alice@example.com", "Enabled", internal_reply="edited")
    assert _oof_activation_id(factory) == 1


async def test_set_user_oof_toggle_off_then_on_bumps_and_purges_log(ews: Fixture) -> None:
    """Disabling then re-enabling bumps again and purges the stale reply-once rows."""
    factory, client = ews
    c = _make_client(client)
    await c.set_user_oof("alice@example.com", "Enabled")
    assert _oof_activation_id(factory) == 1
    with session_scope(factory) as session:
        settings = session.scalar(select(OofSettings))
        assert settings is not None
        session.add(
            OofReplyLog(user_id=settings.user_id, activation_id=1, sender="bob@example.net")
        )
    await c.set_user_oof("alice@example.com", "Disabled")
    assert _oof_activation_id(factory) == 1  # disabling never bumps
    await c.set_user_oof("alice@example.com", "Enabled")
    assert _oof_activation_id(factory) == 2
    with session_scope(factory) as session:
        assert session.scalars(select(OofReplyLog)).all() == []


# --------------------------------------------------------------------------- #
# SendItem
# --------------------------------------------------------------------------- #


async def test_send_item_queues_saved_draft(ews: Fixture) -> None:
    factory, client = ews
    ews_client = _make_client(client)
    draft = EmailMessage()
    draft["From"] = "Alice Example <alice@example.com>"
    draft["To"] = "Bob Sender <bob@example.net>"
    draft["Subject"] = "Outbound"
    draft.set_content("send me")

    (created,) = await ews_client.create_item("SaveOnly", mime=draft.as_bytes())
    assert created.get("ResponseClass") == "Success"
    draft_id = _item_id_attrs(_single_item(created))[0]

    (sent,) = await ews_client.send_item(draft_id)
    assert sent.get("ResponseClass") == "Success"
    assert _response_code(sent) == "NoError"

    with session_scope(factory) as session:
        queued = session.scalar(select(OutboundMessage))
        assert queued is not None
        assert queued.state == OutboundState.QUEUED
        assert queued.envelope_from == "alice@example.com"
        assert json.loads(queued.envelope_to) == ["bob@example.net"]


async def test_send_item_consumes_draft_and_files_sent_copy(ews: Fixture) -> None:
    """SendItem(SaveItemToFolder) sends the draft, removes it from Drafts, and files a
    copy into Sent Items (MS-OXWSMSG send flow — the SUT-gated interop cases' proxy)."""
    from pyexchangeserver.store import Item
    from pyexchangeserver.store.service import folder_by_role

    factory, client = ews
    c = _make_client(client)
    draft = EmailMessage()
    draft["From"] = "Alice Example <alice@example.com>"
    draft["To"] = "bob@example.net"
    draft["Subject"] = "Consumed"
    draft.set_content("bye")
    (created,) = await c.create_item("SaveOnly", mime=draft.as_bytes())
    draft_id = _item_id_attrs(_single_item(created))[0]

    (sent,) = await c.send_item(draft_id, save_to_sent=True)
    assert sent.get("ResponseClass") == "Success"

    (gone,) = await c.get_item(draft_id, shape="IdOnly")
    assert gone.get("ResponseClass") == "Error"  # the draft was consumed

    with session_scope(factory) as store:
        mailbox = store.scalar(select(Mailbox))
        assert mailbox is not None
        sent_folder = folder_by_role(store, mailbox.id, SpecialFolder.SENT)
        assert sent_folder is not None
        subjects = [
            i.subject for i in store.scalars(select(Item).where(Item.folder_id == sent_folder.id))
        ]
        assert "Consumed" in subjects


async def test_send_item_recomposes_create_attachment_into_mime(ews: Fixture) -> None:
    """A CreateAttachment added after a SaveOnly draft is recomposed into the sent
    MIME (else the verbatim mime_blob would drop it), and the client's threading
    headers survive ([MS-OXWSCORE] SendItem / [MS-OXWSATT])."""
    factory, client = ews
    c = _make_client(client)
    draft = EmailMessage()
    draft["From"] = "Alice Example <alice@example.com>"
    draft["To"] = "bob@example.net"
    draft["Subject"] = "With attachment"
    draft["Message-ID"] = "<draft-att@example.com>"
    draft["In-Reply-To"] = "<orig@example.net>"
    draft["References"] = "<a@example.net> <orig@example.net>"
    draft.set_content("see attached")
    (created,) = await c.create_item("SaveOnly", mime=draft.as_bytes())
    draft_id = _item_id_attrs(_single_item(created))[0]

    (attached,) = await c.create_attachment(draft_id, "report.pdf", "application/pdf", _PDF_BYTES)
    assert _response_code(attached) == "NoError"

    (sent,) = await c.send_item(draft_id)
    assert _response_code(sent) == "NoError"

    with session_scope(factory) as session:
        queued = session.scalar(select(OutboundMessage))
        assert queued is not None
        wire = message_from_bytes(queued.mime_blob, policy=default_policy)
        # The client's In-Reply-To/References threading headers and MIME identity
        # survive the recompose untouched.
        assert wire["In-Reply-To"] == "<orig@example.net>"
        assert wire["References"] == "<a@example.net> <orig@example.net>"
        assert wire["Subject"] == "With attachment"
        payloads = [
            (part.get_filename(), part.get_payload(decode=True)) for part in wire.iter_attachments()
        ]
        assert ("report.pdf", _PDF_BYTES) in payloads


async def test_send_item_relays_meeting_draft_byte_identical(
    ews: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An IPM.Schedule.* draft's method-bearing iMIP bytes are authoritative — even
    with a stored Attachment row present, SendItem relays them verbatim, never
    recomposing (see meetings.py; the recompose skip predicate)."""
    from pyexchangeserver.ews.operations import sending as senditem_module
    from pyexchangeserver.store.service import folder_by_role

    factory, client = ews
    meeting_raw = (
        b"From: alice@example.com\r\n"
        b"To: bob@example.net\r\n"
        b"Subject: Sync\r\n"
        b'Content-Type: text/calendar; method=REQUEST; charset="utf-8"\r\n'
        b"\r\n"
        b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nMETHOD:REQUEST\r\nEND:VCALENDAR\r\n"
    )
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        drafts = folder_by_role(session, mailbox.id, SpecialFolder.DRAFTS)
        assert drafts is not None
        item = create_item(
            session,
            folder=drafts,
            message_class="IPM.Schedule.Meeting.Request",
            subject="Sync",
            mime_blob=meeting_raw,
            attachments=[Attachment(name="invite.ics", content_type="text/calendar", content=b"x")],
        )
        meeting_id = encode_item_id(mailbox.id, item.mid)

    captured: list[bytes] = []
    prepare_submission = senditem_module.prepare_submission

    def _capture(raw_mime: bytes, **kwargs: Any) -> Any:
        captured.append(raw_mime)
        return prepare_submission(raw_mime, **kwargs)

    # (SendItem hands its bytes to the wire preparation, ``prepare_submission``, before its write
    # transaction opens; it used to hand them to ``submit``, inside it.)
    monkeypatch.setattr(senditem_module, "prepare_submission", _capture)
    (sent,) = await _make_client(client).send_item(meeting_id)
    assert _response_code(sent) == "NoError"
    assert captured == [meeting_raw]  # relayed byte-identical, no recompose


async def test_send_item_rejects_forged_from_draft(ews: Fixture) -> None:
    """A SaveOnly draft whose raw MimeContent forges the From (SaveOnly is not a
    submit, so the draft is stored as-is) is refused at SendItem — the submit
    surface — with ErrorSendAsDenied. This is the EWS anti-spoof parity gate: an
    authenticated caller must not relay mail as someone else, even by stashing the
    forged From in a draft first ([MS-ASCMD] 2.2.1.17, mirrored on EWS)."""
    factory, client = ews
    c = _make_client(client)
    draft = EmailMessage()
    draft["From"] = "eve@evil.example"  # not alice, and no send-on-behalf grant
    draft["To"] = "bob@example.net"
    draft["Subject"] = "spoofed"
    draft.set_content("i am not alice")
    (created,) = await c.create_item("SaveOnly", mime=draft.as_bytes())
    assert created.get("ResponseClass") == "Success"  # saving a draft is allowed
    draft_id = _item_id_attrs(_single_item(created))[0]

    (sent,) = await c.send_item(draft_id)
    assert sent.get("ResponseClass") == "Error"
    assert _response_code(sent) == "ErrorSendAsDenied"

    # Refused before relay: nothing was queued and the draft was not consumed.
    with session_scope(factory) as session:
        assert session.scalar(select(OutboundMessage)) is None
    (still,) = await c.get_item(draft_id, shape="IdOnly")
    assert still.get("ResponseClass") == "Success"


async def test_send_item_no_attachment_draft_relays_unchanged(
    ews: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A SaveOnly draft with no CreateAttachment is relayed byte-identical — the
    recompose reserializes only when there is an attachment row to append."""
    from pyexchangeserver.ews.operations import sending as senditem_module

    factory, client = ews
    c = _make_client(client)
    draft = EmailMessage()
    draft["From"] = "Alice Example <alice@example.com>"
    draft["To"] = "bob@example.net"
    draft["Subject"] = "Plain"
    draft["Message-ID"] = "<plain@example.com>"
    draft.set_content("no attachments here")
    draft_bytes = draft.as_bytes()
    (created,) = await c.create_item("SaveOnly", mime=draft_bytes)
    draft_id = _item_id_attrs(_single_item(created))[0]

    captured: list[bytes] = []
    prepare_submission = senditem_module.prepare_submission

    def _capture(raw_mime: bytes, **kwargs: Any) -> Any:
        captured.append(raw_mime)
        return prepare_submission(raw_mime, **kwargs)

    # (SendItem hands its bytes to the wire preparation, ``prepare_submission``, before its write
    # transaction opens; it used to hand them to ``submit``, inside it.)
    monkeypatch.setattr(senditem_module, "prepare_submission", _capture)
    (sent,) = await c.send_item(draft_id)
    assert _response_code(sent) == "NoError"
    assert captured == [draft_bytes]  # untouched — no reserialization


# --------------------------------------------------------------------------- #
# MarkAllItemsAsRead / MarkAsJunk
# --------------------------------------------------------------------------- #


async def test_mark_all_items_as_read_flips_flags(ews: Fixture) -> None:
    factory, client = ews
    first = _deliver(factory, _message("Unread one", "a"))
    second = _deliver(factory, _message("Unread two", "b"))
    with session_scope(factory) as session:
        assert _db_item(session, first).is_read is False
        assert _db_item(session, second).is_read is False

    (message,) = await _make_client(client).mark_all_read("inbox")
    assert message.get("ResponseClass") == "Success"
    assert _response_code(message) == "NoError"
    with session_scope(factory) as session:
        assert _db_item(session, first).is_read is True
        assert _db_item(session, second).is_read is True


async def test_mark_as_junk_moves_item_to_junk(ews: Fixture) -> None:
    factory, client = ews
    item_id = _deliver(factory, _message("Spammy", "junk me"))
    assert _item_folder_role(factory, item_id) == SpecialFolder.INBOX.value

    (message,) = await _make_client(client).mark_as_junk(item_id)
    assert message.get("ResponseClass") == "Success"
    assert _response_code(message) == "NoError"
    moved = _find(message, _m("MovedItemId"))
    # A move gives the item a NEW ItemId (MovedItemId is the new one, as on Exchange).
    moved_id = moved.get("Id")
    assert moved_id is not None and moved_id != item_id
    assert moved.get("ChangeKey")
    assert _item_folder_role(factory, moved_id) == SpecialFolder.JUNK.value


async def test_delete_attachment_on_deleted_id_errors_with_root_item_id(ews: Fixture) -> None:
    """MS-OXWSATT S01_TC13 step 4: DeleteAttachment on an already-deleted id fails
    with ErrorInvalidAttachmentId, and the response still carries the required
    <m:RootItemId> (both attributes use='required') — else it fails XSD (#24)."""
    factory, client = ews
    item_id = _deliver(factory, _message("With attachment", "body", attachment=_PDF_BYTES))
    ews_client = _make_client(client)
    (fetched,) = await ews_client.get_item(item_id)
    metadata = _find(_find(_single_item(fetched), _t("Attachments")), _t("FileAttachment"))
    attachment_id = _find(metadata, _t("AttachmentId")).get("Id")
    assert attachment_id

    (deleted,) = await ews_client.delete_attachment(attachment_id)
    assert _response_code(deleted) == "NoError"

    # Delete the now-gone attachment id again -> Error, but RootItemId is present.
    (again,) = await ews_client.delete_attachment(attachment_id)
    assert again.get("ResponseClass") == "Error"
    assert _response_code(again) == "ErrorInvalidAttachmentId"
    root = again.find(_m("RootItemId"))
    assert root is not None and root.get("RootItemId") and root.get("RootItemChangeKey")
