"""EWS contact-photo bridge — the EAS ``Picture`` property
bag ([MS-ASCNTC]) projected as a synthetic ``t:FileAttachment`` (with
``t:IsContactPhoto``) plus a ``t:HasPicture`` discovery hint, without ever
creating a real :class:`~pyexchangeserver.store.models.Attachment` row. The
synthetic AttachmentId encodes the reserved high sentinel ordinal
(:data:`pyexchangeserver.ews.attachments.PHOTO_ATTACH_NUMBER`); GetAttachment
serves its bytes straight from the bag (base64 passed through unchanged).

The READ-side classes exercise GetItem/GetAttachment. The
WRITE-BACK classes (below the read-side ones) exercise
CreateAttachment/DeleteAttachment routing an ``IsContactPhoto`` FileAttachment
into/out of the same bag — the Mac-writes/iPhone-reads direction.

Strictly gated — a photo-less Contact and a plain Message with a real file
attachment must stay byte-identical to `main` (the MS-OXWSCONT
S01_TC01_VerifyContactItemWithRequiredElement / MS-OXWSATT
S01_TC01_ProcessFileAttachment / S01_TC13_GetAndDeleteUnsuccessful guards),
so most of this module asserts absence as strongly as presence.
"""

from __future__ import annotations

import base64
from collections.abc import AsyncIterator
from email.message import EmailMessage
from pathlib import Path
from xml.etree.ElementTree import Element
from xml.sax.saxutils import escape, quoteattr

import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.dataclasses.contacts import EWS_PHOTO_MAX_BASE64, PICTURE_MAX_BASE64
from pyexchangeserver.ews.attachments import (
    PHOTO_ATTACH_NUMBER,
    decode_attachment_id,
    encode_attachment_id,
)
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.fieldmaps import PT_UNICODE
from pyexchangeserver.ews.items import encode_item_id
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    Attachment,
    Folder,
    Item,
    ItemProperty,
    Mailbox,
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
_PICTURE_BYTES = b"\xff\xd8\xff\xe0not-really-a-jpeg-but-stable-bytes\n"
_PICTURE_B64 = base64.b64encode(_PICTURE_BYTES).decode("ascii")


def _line_wrapped(b64: str, width: int = 16) -> str:
    """Simulate MIME-style line-wrapping of base64 text (shortened from the
    usual 76 columns so a short test payload actually wraps across several
    lines) — legal under xs:base64Binary's lexical space, which permits
    whitespace between quartets."""
    return "\r\n".join(b64[i : i + width] for i in range(0, len(b64), width))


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


def _text(parent: Element, tag: str) -> str | None:
    node = parent.find(tag)
    return node.text if node is not None else None


def _find(parent: Element, tag: str) -> Element:
    node = parent.find(tag)
    assert node is not None, f"missing <{tag}>"
    return node


def _seed_contact(
    factory: sessionmaker[Session], subject: str, *, picture: str | None = None
) -> str:
    """Create a Contacts-folder item, optionally carrying a Picture bag value
    exactly as an EAS Sync Add would leave it; return its opaque ItemId Id."""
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
        properties = (
            [
                ItemProperty(
                    prop_key="eas:Contacts:Picture", prop_type=PT_UNICODE, value_text=picture
                )
            ]
            if picture is not None
            else []
        )
        item = create_item(
            session,
            folder=folder,
            message_class="IPM.Contact",
            subject=subject,
            properties=properties,
        )
        return encode_item_id(mailbox.id, item.mid)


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


async def test_contact_with_photo_emits_synthetic_file_attachment(ews: Fixture) -> None:
    factory, client = ews
    item_id = _seed_contact(factory, "Photo Carol", picture=_PICTURE_B64)
    ews_client = _make_client(client)

    (message,) = await ews_client.get_item(item_id)
    assert message.get("ResponseClass") == "Success"
    item = _single_item(message)
    assert _text(item, _t("HasPicture")) == "true"

    attachments = _find(item, _t("Attachments"))
    (file_attachment,) = list(attachments)
    assert file_attachment.tag == _t("FileAttachment")

    attachment_id = _find(file_attachment, _t("AttachmentId")).get("Id")
    assert attachment_id
    decoded = decode_attachment_id(attachment_id)
    assert decoded is not None
    assert decoded[2] == PHOTO_ATTACH_NUMBER

    assert _text(file_attachment, _t("Name")) == "ContactPicture.jpg"
    assert _text(file_attachment, _t("ContentType")) == "image/jpeg"
    assert _text(file_attachment, _t("Size")) == str(len(_PICTURE_BYTES))
    assert _text(file_attachment, _t("IsInline")) == "false"
    assert _text(file_attachment, _t("IsContactPhoto")) == "true"
    # Metadata only — the bytes are GetAttachment's job.
    assert file_attachment.find(_t("Content")) is None


async def test_get_attachment_serves_contact_photo_bytes(ews: Fixture) -> None:
    factory, client = ews
    item_id = _seed_contact(factory, "Photo Dana", picture=_PICTURE_B64)
    ews_client = _make_client(client)

    (fetched,) = await ews_client.get_item(item_id)
    metadata = _find(_find(_single_item(fetched), _t("Attachments")), _t("FileAttachment"))
    attachment_id = _find(metadata, _t("AttachmentId")).get("Id")
    assert attachment_id

    (served,) = await ews_client.get_attachment(attachment_id)
    assert served.get("ResponseClass") == "Success"
    assert _response_code(served) == "NoError"
    file_attachment = _find(_find(served, _m("Attachments")), _t("FileAttachment"))
    assert _find(file_attachment, _t("AttachmentId")).get("Id") == attachment_id
    # The stored base64 TEXT passed through unchanged — not re-encoded.
    assert _text(file_attachment, _t("Content")) == _PICTURE_B64
    assert base64.b64decode(_text(file_attachment, _t("Content")) or "") == _PICTURE_BYTES
    assert _text(file_attachment, _t("IsContactPhoto")) == "true"


async def test_legacy_wrapped_picture_bag_still_serves_as_photo(ews: Fixture) -> None:
    """A bag stored with embedded line-wrapping (legal under
    xs:base64Binary's lexical space, and exactly what a legacy row written
    before write-side normalization could hold) still reads as a photo — the
    read side normalizes rather than treating whitespace as corruption — and
    GetAttachment serves the content back UNWRAPPED, still decoding to the
    original bytes."""
    factory, client = ews
    wrapped = _line_wrapped(_PICTURE_B64)
    assert "\n" in wrapped  # sanity: this actually exercises wrapping
    item_id = _seed_contact(factory, "Photo Oscar", picture=wrapped)
    ews_client = _make_client(client)

    (message,) = await ews_client.get_item(item_id)
    assert message.get("ResponseClass") == "Success"
    item = _single_item(message)
    assert _text(item, _t("HasPicture")) == "true"
    file_attachment = _find(_find(item, _t("Attachments")), _t("FileAttachment"))
    assert _text(file_attachment, _t("Size")) == str(len(_PICTURE_BYTES))

    attachment_id = _find(file_attachment, _t("AttachmentId")).get("Id")
    assert attachment_id
    (served,) = await ews_client.get_attachment(attachment_id)
    assert served.get("ResponseClass") == "Success"
    content = _text(_find(_find(served, _m("Attachments")), _t("FileAttachment")), _t("Content"))
    assert content == _PICTURE_B64  # unwrapped, not the as-stored wrapped text
    assert base64.b64decode(content or "") == _PICTURE_BYTES


async def test_photoless_contact_emits_no_synthetic_attachment(ews: Fixture) -> None:
    factory, client = ews
    item_id = _seed_contact(factory, "No Photo Erin")
    ews_client = _make_client(client)

    (message,) = await ews_client.get_item(item_id)
    assert message.get("ResponseClass") == "Success"
    item = _single_item(message)
    # The CONT S01_TC01 byte-identity guard: no synthesized elements at all.
    assert item.find(_t("Attachments")) is None
    assert item.find(_t("HasPicture")) is None


async def test_poisoned_picture_bag_does_not_500_get_or_find_item(ews: Fixture) -> None:
    """Fix #4 (defense-in-depth, HIGH/HTTP 500): a Picture bag holding
    invalid base64 — e.g. written before the CreateAttachment/EAS validation
    in this fix existed — must degrade to "no photo" on read, never raise
    binascii.Error out of the serializer. Before the fix, GetItem's
    ``len(base64.b64decode(bag))`` call in
    ``_contact_photo_file_attachment`` blew up and FindItem 500'd the whole
    Contacts folder listing because of this one poisoned contact."""
    factory, client = ews
    item_id = _seed_contact(factory, "Photo Poison", picture="not-valid-base64!!")
    ews_client = _make_client(client)

    (message,) = await ews_client.get_item(item_id)
    assert message.get("ResponseClass") == "Success"
    item = _single_item(message)
    # No synthetic photo FileAttachment surfaced — but no crash either. The
    # HasPicture hint is gated on the same decodability check
    # (_decode_contact_photo), so it degrades to absent here too — see
    # test_corrupt_picture_bag_serializes_as_no_photo below for the explicit
    # assertion of that.
    assert item.find(_t("Attachments")) is None

    (find_message,) = await ews_client.find_item("contacts")
    assert find_message.get("ResponseClass") == "Success"


async def test_corrupt_picture_bag_serializes_as_no_photo(ews: Fixture) -> None:
    """A pre-fix row — a Picture bag stored before write-side base64
    validation existed (:func:`_store_contact_photo`,
    :meth:`pyexchangeserver.eas.dataclasses.contacts.ContactsClass.create`) —
    must not fault GetItem. It degrades to "no photo" (no synthetic
    FileAttachment, no HasPicture hint) exactly like a photo-less contact,
    while the rest of the contact's fields still serialize normally."""
    factory, client = ews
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
        item = create_item(
            session,
            folder=folder,
            message_class="IPM.Contact",
            subject="Corrupt Jane",
            properties=[
                ItemProperty(
                    prop_key="eas:Contacts:FirstName", prop_type=PT_UNICODE, value_text="Jane"
                ),
                ItemProperty(
                    prop_key="eas:Contacts:Picture",
                    prop_type=PT_UNICODE,
                    value_text="<not&valid!base64>",
                ),
            ],
        )
        item_id = encode_item_id(mailbox.id, item.mid)

    ews_client = _make_client(client)
    (message,) = await ews_client.get_item(item_id)
    assert message.get("ResponseClass") == "Success"
    item_el = _single_item(message)
    # The rest of the contact still serializes.
    assert _text(item_el, _t("Subject")) == "Corrupt Jane"
    assert _text(item_el, _t("GivenName")) == "Jane"
    # But the photo surface degrades cleanly rather than raising.
    assert item_el.find(_t("Attachments")) is None
    assert item_el.find(_t("HasPicture")) is None


async def test_get_attachment_corrupt_picture_bag_falls_through_cleanly(ews: Fixture) -> None:
    """GetAttachment against the photo sentinel id for a contact whose bag is
    corrupt must not raise either — it falls through to the ordinary bad-id
    error shape (S01_TC13), same as a photo-less contact's sentinel id."""
    factory, client = ews
    _seed_contact(factory, "Photo Kelly", picture="!!!not-base64!!!")
    ews_client = _make_client(client)

    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        item = session.scalar(select(Item).where(Item.message_class == "IPM.Contact"))
        assert item is not None
        sentinel_id = encode_attachment_id(mailbox.id, item.mid, PHOTO_ATTACH_NUMBER)

    (response,) = await ews_client.get_attachment(sentinel_id)
    assert response.get("ResponseClass") == "Error"
    assert _response_code(response) == "ErrorInvalidAttachmentId"


async def test_get_attachment_foreign_id_still_errors(ews: Fixture) -> None:
    factory, client = ews
    ews_client = _make_client(client)
    # A well-formed photo-sentinel id minted for a mailbox that isn't alice's,
    # and plain garbage — both must fall through to the ordinary error shape
    # (the S01_TC13 guard), never a 500 or a leaked cross-mailbox photo.
    foreign_photo_id = encode_attachment_id(999_999, 1, PHOTO_ATTACH_NUMBER)
    foreign, garbage = await ews_client.get_attachment(foreign_photo_id, "!!!not-an-id!!!")
    for response in (foreign, garbage):
        assert response.get("ResponseClass") == "Error"
        assert _response_code(response) == "ErrorInvalidAttachmentId"
        # AttachmentInfoResponseMessageType requires <m:Attachments> even on
        # error, so the empty element must be present (#24, R1339).
        assert response.find(_m("Attachments")) is not None


async def test_message_file_attachment_metadata_unchanged(ews: Fixture) -> None:
    factory, client = ews
    item_id = _deliver(factory, _message("With file", "see attached", attachment=_PDF_BYTES))
    ews_client = _make_client(client)

    (message,) = await ews_client.get_item(item_id)
    item = _single_item(message)
    assert _text(item, _t("HasAttachments")) == "true"
    attachments = _find(item, _t("Attachments"))
    (file_attachment,) = list(attachments)
    assert file_attachment.tag == _t("FileAttachment")
    assert _text(file_attachment, _t("Name")) == "report.pdf"
    assert _text(file_attachment, _t("ContentType")) == "application/pdf"
    assert _text(file_attachment, _t("Size")) == str(len(_PDF_BYTES))
    # Real (Message) file attachments never carry IsContactPhoto — the
    # synthetic helper only ever fires for a Contact's Picture bag.
    assert file_attachment.find(_t("IsContactPhoto")) is None
    assert item.find(_t("HasPicture")) is None


# --------------------------------------------------------------------------- #
# Write-back: CreateAttachment/DeleteAttachment IsContactPhoto
# --------------------------------------------------------------------------- #


async def _create_photo_attachment(
    ews_client: EwsClient, parent_item_id: str, content_b64: str
) -> Element:
    """A hand-rolled CreateAttachment carrying IsContactPhoto=true (the
    EwsClient.create_attachment helper has no flag for it, so this builds the
    wire body directly — mirroring EwsClient.create_attachment's own shape);
    return the m:CreateAttachmentResponseMessage.

    ``content_b64`` is XML-escaped when embedded (not assumed to already be
    XML-safe) so a caller can exercise Content text that itself contains
    ``<``/``&``/``>`` — a legal, XML-escaped-on-the-wire value the parser
    unescapes back to those literal characters, exactly what a malicious or
    buggy client could send as a non-base64 payload.
    """
    body_xml = (
        "<m:CreateAttachment>"
        f"<m:ParentItemId Id={quoteattr(parent_item_id)}/>"
        "<m:Attachments><t:FileAttachment>"
        "<t:Name>ContactPicture.jpg</t:Name>"
        "<t:ContentType>image/jpeg</t:ContentType>"
        "<t:IsContactPhoto>true</t:IsContactPhoto>"
        f"<t:Content>{escape(content_b64)}</t:Content>"
        "</t:FileAttachment></m:Attachments>"
        "</m:CreateAttachment>"
    )
    response = await ews_client.call(body_xml)
    (message,) = response.findall(
        f"{_m('ResponseMessages')}/{_m('CreateAttachmentResponseMessage')}"
    )
    return message


def _picture_bag(factory: sessionmaker[Session]) -> str | None:
    """The stored Picture bag ``value_text`` for the (sole) Contact item, or
    None when no row exists."""
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.message_class == "IPM.Contact"))
        assert item is not None
        row = next((p for p in item.properties if p.prop_key == "eas:Contacts:Picture"), None)
        return row.value_text if row is not None else None


def _attachment_count(factory: sessionmaker[Session]) -> int:
    """How many real Attachment rows exist across the mailbox."""
    with session_scope(factory) as session:
        return len(session.scalars(select(Attachment)).all())


async def test_create_attachment_iscontactphoto_stores_picture_bag(ews: Fixture) -> None:
    factory, client = ews
    item_id = _seed_contact(factory, "Photo Frank")
    ews_client = _make_client(client)

    message = await _create_photo_attachment(ews_client, item_id, _PICTURE_B64)
    assert message.get("ResponseClass") == "Success"
    assert _response_code(message) == "NoError"

    file_attachment = _find(_find(message, _m("Attachments")), _t("FileAttachment"))
    attachment_id_el = _find(file_attachment, _t("AttachmentId"))
    attachment_id = attachment_id_el.get("Id")
    assert attachment_id
    decoded = decode_attachment_id(attachment_id)
    assert decoded is not None
    assert decoded[2] == PHOTO_ATTACH_NUMBER
    assert attachment_id_el.get("RootItemId") == item_id
    assert attachment_id_el.get("RootItemChangeKey")

    assert _picture_bag(factory) == _PICTURE_B64
    # The photo never creates a real Attachment row — only the bag changes.
    assert _attachment_count(factory) == 0


async def test_create_attachment_photo_over_48kb_accepted(ews: Fixture) -> None:
    """macOS Contacts sets photos far over EAS's 48 KB ([MS-ASCNTC] R384). EWS must
    take them (the old 48 KB parity answered ErrorInvalidArgument on every Mac photo edit);
    the EAS serializer, not this write path, keeps them off the phone."""
    factory, client = ews
    item_id = _seed_contact(factory, "Photo Grace", picture=_PICTURE_B64)
    ews_client = _make_client(client)

    big = base64.b64encode(b"\xff\xd8" + b"\x00" * (100 * 1024)).decode("ascii")
    assert len(big) > PICTURE_MAX_BASE64
    message = await _create_photo_attachment(ews_client, item_id, big)
    assert message.get("ResponseClass") == "Success"
    assert _response_code(message) == "NoError"
    assert _picture_bag(factory) == big
    assert _attachment_count(factory) == 0


async def test_create_attachment_photo_over_1mib_rejected(ews: Fixture) -> None:
    """EWS has a ceiling too: 1 MiB of base64 text. A valid base64 payload past it is
    ErrorInvalidArgument and the stored photo is left exactly as it was."""
    factory, client = ews
    item_id = _seed_contact(factory, "Photo Grace", picture=_PICTURE_B64)
    ews_client = _make_client(client)

    oversized = "A" * (EWS_PHOTO_MAX_BASE64 + 4)  # whole quartets: valid base64, too big
    message = await _create_photo_attachment(ews_client, item_id, oversized)
    assert message.get("ResponseClass") == "Error"
    assert _response_code(message) == "ErrorInvalidArgument"
    assert _picture_bag(factory) == _PICTURE_B64
    assert _attachment_count(factory) == 0

    at_the_limit = "A" * EWS_PHOTO_MAX_BASE64
    message = await _create_photo_attachment(ews_client, item_id, at_the_limit)
    assert message.get("ResponseClass") == "Success"
    assert _picture_bag(factory) == at_the_limit


async def test_create_attachment_photo_invalid_base64_rejected(ews: Fixture) -> None:
    """Fix #4: a well-formed-length-but-undecodable Content (e.g. "abc") must
    be rejected the same way an oversized one is — never stored verbatim,
    because the bag is later re-serialized byte-for-byte by GetItem/FindItem
    (serializers._contact_photo_file_attachment), and a bad base64.b64decode
    there would 500 the whole Contacts folder."""
    factory, client = ews
    item_id = _seed_contact(factory, "Photo Ivy", picture=_PICTURE_B64)
    ews_client = _make_client(client)

    message = await _create_photo_attachment(ews_client, item_id, "abc")
    assert message.get("ResponseClass") == "Error"
    assert _response_code(message) == "ErrorInvalidArgument"
    # The bag is left exactly as it was, never partially overwritten.
    assert _picture_bag(factory) == _PICTURE_B64
    assert _attachment_count(factory) == 0


async def test_create_attachment_photo_bad_base64_rejected(ews: Fixture) -> None:
    """A non-base64 t:Content — containing the XML-special characters that
    would otherwise corrupt every future GetItem/GetAttachment response for
    this contact (the read bridge emits the stored text verbatim) — is
    rejected with ErrorInvalidArgument and never reaches the Picture bag."""
    factory, client = ews
    item_id = _seed_contact(factory, "Photo Grace")
    ews_client = _make_client(client)

    message = await _create_photo_attachment(ews_client, item_id, "<bad&content>")
    assert message.get("ResponseClass") == "Error"
    assert _response_code(message) == "ErrorInvalidArgument"
    assert _picture_bag(factory) is None
    assert _attachment_count(factory) == 0


async def test_create_attachment_photo_bad_base64_leaves_existing_bag_untouched(
    ews: Fixture,
) -> None:
    """Parity with the 48KB-oversized case: rejecting an invalid replacement
    must never partially overwrite an already-stored valid photo."""
    factory, client = ews
    item_id = _seed_contact(factory, "Photo Heidi", picture=_PICTURE_B64)
    ews_client = _make_client(client)

    message = await _create_photo_attachment(ews_client, item_id, "not-base64!")
    assert message.get("ResponseClass") == "Error"
    assert _response_code(message) == "ErrorInvalidArgument"
    assert _picture_bag(factory) == _PICTURE_B64
    assert _attachment_count(factory) == 0


async def test_create_attachment_photo_wrapped_base64_accepted_and_normalized(
    ews: Fixture,
) -> None:
    """xs:base64Binary's lexical space permits whitespace between quartets —
    MIME's 76-column line-wrapping is a common, fully conformant instance.
    CreateAttachment must accept it (not ErrorInvalidArgument), store the
    NORMALIZED (unwrapped) form, and GetAttachment must serve that unwrapped
    form back, still decoding to the original bytes."""
    factory, client = ews
    item_id = _seed_contact(factory, "Photo Nora")
    ews_client = _make_client(client)

    wrapped = _line_wrapped(_PICTURE_B64)
    assert "\n" in wrapped  # sanity: this actually exercises wrapping

    message = await _create_photo_attachment(ews_client, item_id, wrapped)
    assert message.get("ResponseClass") == "Success"
    assert _response_code(message) == "NoError"
    assert _picture_bag(factory) == _PICTURE_B64  # stored unwrapped, not as-received

    file_attachment = _find(_find(message, _m("Attachments")), _t("FileAttachment"))
    attachment_id = _find(file_attachment, _t("AttachmentId")).get("Id")
    assert attachment_id

    (served,) = await ews_client.get_attachment(attachment_id)
    assert served.get("ResponseClass") == "Success"
    content = _text(_find(_find(served, _m("Attachments")), _t("FileAttachment")), _t("Content"))
    assert content == _PICTURE_B64
    assert base64.b64decode(content or "") == _PICTURE_BYTES


async def test_create_attachment_photo_round_trips_through_get_attachment(ews: Fixture) -> None:
    """Regression fence: a valid photo still round-trips CreateAttachment ->
    GetAttachment completely unchanged after the write-side base64
    validation and read-side escaping added alongside it."""
    factory, client = ews
    item_id = _seed_contact(factory, "Photo Liam")
    ews_client = _make_client(client)

    message = await _create_photo_attachment(ews_client, item_id, _PICTURE_B64)
    assert message.get("ResponseClass") == "Success"
    file_attachment = _find(_find(message, _m("Attachments")), _t("FileAttachment"))
    attachment_id = _find(file_attachment, _t("AttachmentId")).get("Id")
    assert attachment_id

    (served,) = await ews_client.get_attachment(attachment_id)
    assert served.get("ResponseClass") == "Success"
    served_file_attachment = _find(_find(served, _m("Attachments")), _t("FileAttachment"))
    content = _text(served_file_attachment, _t("Content"))
    assert content == _PICTURE_B64
    assert base64.b64decode(content or "") == _PICTURE_BYTES


async def test_delete_attachment_photo_clears_bag(ews: Fixture) -> None:
    factory, client = ews
    item_id = _seed_contact(factory, "Photo Henry", picture=_PICTURE_B64)
    ews_client = _make_client(client)

    (fetched,) = await ews_client.get_item(item_id)
    metadata = _find(_find(_single_item(fetched), _t("Attachments")), _t("FileAttachment"))
    attachment_id = _find(metadata, _t("AttachmentId")).get("Id")
    assert attachment_id

    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.message_class == "IPM.Contact"))
        assert item is not None
        change_number_before = item.change_number

    (deleted,) = await ews_client.delete_attachment(attachment_id)
    assert deleted.get("ResponseClass") == "Success"
    assert _response_code(deleted) == "NoError"
    root = _find(deleted, _m("RootItemId"))
    assert root.get("RootItemId") == item_id
    assert root.get("RootItemChangeKey")

    # An empty value, as when a phone clears its photo: that is how the phones are told of it.
    assert _picture_bag(factory) == ""
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.message_class == "IPM.Contact"))
        assert item is not None
        assert item.change_number > change_number_before

    # Confirmed gone over GetItem too — no synthetic attachment, no HasPicture.
    (after,) = await ews_client.get_item(item_id)
    after_item = _single_item(after)
    assert after_item.find(_t("Attachments")) is None
    assert after_item.find(_t("HasPicture")) is None
    # Nor is there anything left to delete.
    (again,) = await ews_client.delete_attachment(attachment_id)
    assert again.get("ResponseClass") == "Error"


async def test_normal_file_attachment_create_delete_unchanged(ews: Fixture) -> None:
    """A Message file attachment (no IsContactPhoto) round-trips a real
    Attachment row exactly as on `main` — the IsContactPhoto routing in
    _create_one/handle_delete_attachment must never fire for it (the
    S01_TC01/S01_TC13 guard)."""
    factory, client = ews
    item_id = _deliver(factory, _message("Bare", "no attachments yet"))
    ews_client = _make_client(client)

    (created,) = await ews_client.create_attachment(item_id, "notes.txt", "text/plain", b"hello")
    assert created.get("ResponseClass") == "Success"
    assert _response_code(created) == "NoError"
    created_id_el = _find(
        _find(_find(created, _m("Attachments")), _t("FileAttachment")), _t("AttachmentId")
    )
    attachment_id = created_id_el.get("Id")
    assert attachment_id
    decoded = decode_attachment_id(attachment_id)
    assert decoded is not None
    assert decoded[2] != PHOTO_ATTACH_NUMBER  # a real ordinal, not the sentinel
    assert decoded[2] == 0
    assert created_id_el.get("RootItemId") == item_id

    assert _attachment_count(factory) == 1

    (deleted,) = await ews_client.delete_attachment(attachment_id)
    assert deleted.get("ResponseClass") == "Success"
    assert _response_code(deleted) == "NoError"

    assert _attachment_count(factory) == 0
