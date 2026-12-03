"""The Default / AllProperties answer carries what Exchange always sends.

[MS-OXWSCORE] 2.2.4.24 ItemType / [MS-OXWSMSG] 2.2.4.10 MessageType: an item is never "without" a
ParentFolderId, a Sensitivity, an Importance, the IsSubmitted .. IsUnmodified flags, a DisplayTo,
a creation time ... The shape used to carry only what had been stored, so a client that asks for
the whole item (MS-OXWSMSG S02_TC01 reads DisplayTo, the CORE shape cases read Importance and
Sensitivity) got a partial one.

Apple Mail 844 / ExchangeSync ask with IdOnly and an explicit property list: what they are
answered is pinned by ``test_ews_item_shapes_ops.py`` and stays as it was.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from email.message import EmailMessage
from pathlib import Path
from xml.etree.ElementTree import Element

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.delivery import deliver
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.items import encode_item_id
from pyexchangeserver.ews.itemshape import XSD_TYPE
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    Mailbox,
    Recipient,
    RecipientType,
    SpecialFolder,
    create_db_engine,
    create_item,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)
from pyexchangeserver.store.service import folder_by_role
from xsd_sequences import in_schema_order

Fixture = tuple[sessionmaker[Session], TestClient]
ALICE = "alice@example.com"
BOB = "bob@example.com"


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'default-shape.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ALICE, "pw", display_name="Alice Example")
        create_user(session, BOB, "pw", display_name="Bob Builder")
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


def _m(local: str) -> str:
    return f"{{{NS_M}}}{local}"


def _names(node: Element) -> list[str]:
    return [child.tag.rsplit("}", 1)[-1] for child in node]


def _ews(client: TestClient, version: str = "Exchange2013_SP1") -> EwsClient:
    return EwsClient(client, username=ALICE, password="pw", version=version)


async def _get(
    client: TestClient,
    item_id: str,
    base: str = "AllProperties",
    *uris: str,
    version: str = "Exchange2013_SP1",
) -> Element:
    extra = (
        "<t:AdditionalProperties>"
        + "".join(f'<t:FieldURI FieldURI="{uri}"/>' for uri in uris)
        + "</t:AdditionalProperties>"
        if uris
        else ""
    )
    response = await _ews(client, version).call(
        f"<m:GetItem><m:ItemShape><t:BaseShape>{base}</t:BaseShape>{extra}</m:ItemShape>"
        f'<m:ItemIds><t:ItemId Id="{item_id}"/></m:ItemIds></m:GetItem>'
    )
    (message,) = response.findall(f"{_m('ResponseMessages')}/{_m('GetItemResponseMessage')}")
    assert message.get("ResponseClass") == "Success", message.findtext(_m("ResponseCode"))
    items = message.find(_m("Items"))
    assert items is not None
    return next(iter(items))


def _mail(
    *,
    sender: str = "Bob Sender <bob@example.net>",
    to: str = "Alice Example <alice@example.com>",
    cc: str | None = "Carol <carol@example.net>",
    subject: str = "Hello",
    **headers: str,
) -> bytes:
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = to
    if cc:
        msg["Cc"] = cc
    msg["Subject"] = subject
    msg["Message-ID"] = "<one@example.net>"
    msg["Date"] = "Tue, 13 Oct 2026 10:00:00 +0000"
    for name, value in headers.items():
        msg[name.replace("_", "-")] = value
    msg.set_content("Hi there")
    return msg.as_bytes()


def _deliver(factory: sessionmaker[Session], raw: bytes) -> str:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        item = deliver(session, mailbox, raw)
        return encode_item_id(mailbox.id, item.mid)


def _file(
    factory: sessionmaker[Session],
    role: SpecialFolder,
    *,
    subject: str = "Filed",
    recipients: tuple[Recipient, ...] = (),
) -> str:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        folder = folder_by_role(session, mailbox.id, role)
        assert folder is not None
        item = create_item(
            session,
            folder=folder,
            message_class="IPM.Note",
            subject=subject,
            recipients=list(recipients),
        )
        return encode_item_id(item.mailbox_id, item.mid)


def _row(kind: RecipientType, name: str, address: str) -> Recipient:
    return Recipient(recipient_type=kind, display_name=name, email_address=address)


# --------------------------------------------------------------------------- #
# A message
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("base", ["Default", "AllProperties"])
async def test_a_message_carries_what_exchange_always_sends(ews: Fixture, base: str) -> None:
    factory, client = ews
    item_id = _deliver(factory, _mail(Importance="high"))

    item = await _get(client, item_id, base)

    names = _names(item)
    for always in (
        "ParentFolderId",
        "Sensitivity",
        "Importance",
        "IsSubmitted",
        "IsDraft",
        "IsFromMe",
        "IsResend",
        "IsUnmodified",
        "DateTimeCreated",
        "ResponseObjects",
        "ReminderIsSet",
        "DisplayCc",
        "DisplayTo",
        "HasAttachments",
        "LastModifiedTime",
        "IsAssociated",
        "Sender",
        "IsReadReceiptRequested",
        "IsDeliveryReceiptRequested",
        "ConversationTopic",
        "IsResponseRequested",
        "ReceivedBy",
        "ReceivedRepresenting",
    ):
        assert always in names, always
    assert names == ["ItemId", *in_schema_order("MessageType", names[1:])]
    assert item.findtext(_t("Importance")) == "High"  # from the mail's own header
    assert item.findtext(_t("Sensitivity")) == "Normal"
    for flag in ("IsSubmitted", "IsDraft", "IsFromMe", "IsResend", "IsAssociated"):
        assert item.findtext(_t(flag)) == "false", flag
    # q1-02: a delivered message nobody has edited IS unmodified ([MS-OXWSCORE] 2.2.4.24 R1614).
    assert item.findtext(_t("IsUnmodified")) == "true"
    assert item.findtext(_t("ReminderIsSet")) == "false"
    assert item.findtext(_t("IsResponseRequested")) == "false"
    assert item.findtext(_t("DisplayTo")) == "Alice Example"
    assert item.findtext(_t("DisplayCc")) == "Carol"
    assert item.findtext(_t("ConversationTopic")) == "Hello"
    parent = item.find(_t("ParentFolderId"))
    assert parent is not None and parent.get("Id") and parent.get("ChangeKey")


async def test_the_parent_folder_id_is_the_id_getfolder_answers(ews: Fixture) -> None:
    factory, client = ews
    item_id = _deliver(factory, _mail())

    item = await _get(client, item_id)
    folder = await _ews(client).get_folder("inbox", shape="IdOnly")
    parent = item.find(_t("ParentFolderId"))
    folder_id = folder[0].find(f".//{_t('FolderId')}")
    assert parent is not None and folder_id is not None
    assert parent.get("Id") == folder_id.get("Id")


async def test_the_sender_of_an_ordinary_message_is_who_it_is_from(ews: Fixture) -> None:
    factory, client = ews
    item_id = _deliver(factory, _mail())

    item = await _get(client, item_id)

    sender = item.find(f"{_t('Sender')}/{_t('Mailbox')}")
    sender_from = item.find(f"{_t('From')}/{_t('Mailbox')}")
    assert sender is not None and sender_from is not None
    assert sender.findtext(_t("EmailAddress")) == "bob@example.net"
    assert sender.findtext(_t("Name")) == "Bob Sender"
    assert sender.findtext(_t("MailboxType")) == "Mailbox"  # [MS-OXWSMSG] R2512
    assert sender.findtext(_t("EmailAddress")) == sender_from.findtext(_t("EmailAddress"))


async def test_apple_mail_844_is_still_answered_no_sender_for_an_ordinary_message(
    ews: Fixture,
) -> None:
    """Mail asks for message:Sender with every message (IdOnly) and has always been answered
    without one for a message nobody sent on behalf of: that answer is kept."""
    factory, client = ews
    item_id = _deliver(factory, _mail())

    item = await _get(client, item_id, "IdOnly", "message:Sender", "message:From")

    assert _names(item) == ["ItemId", "From"]


async def test_display_to_resolves_a_bare_address_through_the_directory(ews: Fixture) -> None:
    """MS-OXWSMSG S02_TC01: a recipient given only as an address reads, in DisplayTo, as the
    name of the mailbox the directory knows it by."""
    factory, client = ews
    item_id = _file(
        factory,
        SpecialFolder.DRAFTS,
        recipients=(
            _row(RecipientType.TO, "", BOB),
            _row(RecipientType.TO, "", "stranger@elsewhere.example"),
            _row(RecipientType.TO, "Given Name", "named@elsewhere.example"),
            _row(RecipientType.CC, "", ALICE.upper()),
        ),
    )

    item = await _get(client, item_id)

    assert item.findtext(_t("DisplayTo")) == ("Bob Builder; stranger@elsewhere.example; Given Name")
    assert item.findtext(_t("DisplayCc")) == "Alice Example"


async def test_a_message_with_no_recipients_still_says_so(ews: Fixture) -> None:
    factory, client = ews
    item_id = _file(factory, SpecialFolder.DRAFTS)

    item = await _get(client, item_id)

    assert item.find(_t("DisplayTo")) is not None and not item.findtext(_t("DisplayTo"))
    assert item.find(_t("DisplayCc")) is not None and not item.findtext(_t("DisplayCc"))


async def test_a_draft_is_not_answerable_and_was_not_received(ews: Fixture) -> None:
    factory, client = ews
    item_id = _file(factory, SpecialFolder.DRAFTS, subject="Half written")

    item = await _get(client, item_id)

    assert item.findtext(_t("IsDraft")) == "true"
    assert item.find(_t("ResponseObjects")) is None
    assert item.find(_t("ReceivedBy")) is None
    assert item.find(_t("ReceivedRepresenting")) is None


async def test_a_received_message_names_the_mailbox_that_received_it(ews: Fixture) -> None:
    factory, client = ews
    item_id = _deliver(factory, _mail())

    item = await _get(client, item_id)

    for tag in ("ReceivedBy", "ReceivedRepresenting"):
        box = item.find(f"{_t(tag)}/{_t('Mailbox')}")
        assert box is not None, tag
        assert box.findtext(_t("Name")) == "Alice Example"
        assert box.findtext(_t("EmailAddress")) == ALICE
        assert box.findtext(_t("MailboxType")) == "Mailbox"


async def test_response_objects_offer_reply_reply_all_and_forward(ews: Fixture) -> None:
    factory, client = ews
    item_id = _deliver(factory, _mail())

    item = await _get(client, item_id)

    objects = item.find(_t("ResponseObjects"))
    assert objects is not None
    assert _names(objects) == ["ReplyToItem", "ReplyAllToItem", "ForwardItem"]


async def test_suppress_read_receipt_is_offered_while_a_receipt_is_owed(ews: Fixture) -> None:
    factory, client = ews
    asked = _deliver(factory, _mail(Disposition_Notification_To="bob@example.net"))

    item = await _get(client, asked)
    objects = item.find(_t("ResponseObjects"))
    assert item.findtext(_t("IsReadReceiptRequested")) == "true"  # from the header
    assert objects is not None and _names(objects)[-1] == "SuppressReadReceipt"
    assert len(_names(objects)) == 4  # MS-OXWSCORE S04_TC17


async def test_a_read_message_owes_no_receipt_response(ews: Fixture) -> None:
    factory, client = ews
    item_id = _deliver(factory, _mail(Disposition_Notification_To="bob@example.net"))
    with session_scope(factory) as session:
        from pyexchangeserver.store import Item

        for item in session.scalars(select(Item)):
            item.is_read = True

    item = await _get(client, item_id)

    objects = item.find(_t("ResponseObjects"))
    assert objects is not None and "SuppressReadReceipt" not in _names(objects)


async def test_a_message_from_myself_is_from_me_in_the_inbox_only(ews: Fixture) -> None:
    factory, client = ews
    to_myself = _deliver(factory, _mail(sender="Alice <alice@example.com>"))
    sent_copy = _file(
        factory,
        SpecialFolder.SENT,
        recipients=(_row(RecipientType.ORIG, "Alice", ALICE), _row(RecipientType.TO, "", BOB)),
    )

    received = await _get(client, to_myself)
    sent = await _get(client, sent_copy)

    assert received.findtext(_t("IsFromMe")) == "true"
    assert sent.findtext(_t("IsFromMe")) == "false"  # not received: the copy of what I sent


async def test_the_conversation_topic_drops_the_reply_prefixes(ews: Fixture) -> None:
    factory, client = ews
    item_id = _deliver(factory, _mail(subject="RE: Fwd: Lunch plans"))

    item = await _get(client, item_id)

    assert item.findtext(_t("ConversationTopic")) == "Lunch plans"


@pytest.mark.parametrize(
    ("uri", "element"),
    [
        ("item:IsSubmitted", "IsSubmitted"),
        ("item:IsFromMe", "IsFromMe"),
        ("item:IsResend", "IsResend"),
        ("item:IsUnmodified", "IsUnmodified"),
        ("item:IsAssociated", "IsAssociated"),
        ("item:DisplayTo", "DisplayTo"),
        ("item:DisplayCc", "DisplayCc"),
        ("item:ResponseObjects", "ResponseObjects"),
        ("message:ConversationTopic", "ConversationTopic"),
        ("message:ReceivedBy", "ReceivedBy"),
        ("message:ReceivedRepresenting", "ReceivedRepresenting"),
        ("message:IsReadReceiptRequested", "IsReadReceiptRequested"),
        ("message:IsDeliveryReceiptRequested", "IsDeliveryReceiptRequested"),
        ("message:IsResponseRequested", "IsResponseRequested"),
        ("item:EffectiveRights", "EffectiveRights"),
    ],
)
async def test_each_of_them_can_be_asked_for_by_name(ews: Fixture, uri: str, element: str) -> None:
    factory, client = ews
    item_id = _deliver(factory, _mail())

    item = await _get(client, item_id, "IdOnly", uri)

    assert _names(item) == ["ItemId", element]


async def test_effective_rights_are_only_answered_when_asked_for(ews: Fixture) -> None:
    factory, client = ews
    item_id = _deliver(factory, _mail())

    plain = await _get(client, item_id)
    asked = await _get(client, item_id, "AllProperties", "item:EffectiveRights")

    assert "EffectiveRights" not in _names(plain)
    rights = asked.find(_t("EffectiveRights"))
    assert rights is not None
    assert [(c.tag.rsplit("}", 1)[-1], c.text) for c in rights] == [
        ("CreateAssociated", "false"),
        ("CreateContents", "false"),
        ("CreateHierarchy", "false"),
        ("Delete", "true"),
        ("Modify", "true"),
        ("Read", "true"),
        ("ViewPrivateItems", "true"),
    ]


# --------------------------------------------------------------------------- #
# The other kinds of item
# --------------------------------------------------------------------------- #

_PIM_ALWAYS = (
    "ParentFolderId",
    "Sensitivity",
    "Importance",
    "IsSubmitted",
    "IsDraft",
    "IsFromMe",
    "IsResend",
    "IsUnmodified",
    "DateTimeCreated",
    "ReminderIsSet",
    "HasAttachments",
    "LastModifiedTime",
    "IsAssociated",
)


@pytest.mark.parametrize(
    ("element", "fields"),
    [
        ("Task", "<t:Subject>Water</t:Subject>"),
        ("Contact", "<t:GivenName>Ann</t:GivenName><t:Surname>Lee</t:Surname>"),
        (
            "CalendarItem",
            "<t:Subject>Lunch</t:Subject><t:Start>2026-10-20T10:00:00Z</t:Start>"
            "<t:End>2026-10-20T11:00:00Z</t:End>",
        ),
    ],
)
async def test_a_pim_item_carries_the_item_level_set_too(
    ews: Fixture, element: str, fields: str
) -> None:
    _factory, client = ews
    (created,) = await _ews(client).create_pim_item(element, fields)
    node = created.find(f".//{_t('ItemId')}")
    assert node is not None

    item = await _get(client, node.get("Id") or "")

    names = _names(item)
    for always in _PIM_ALWAYS:
        assert always in names, always
    assert "DisplayTo" not in names  # a message's
    kind = XSD_TYPE[item.tag.rsplit("}", 1)[-1]]
    assert names == ["ItemId", *in_schema_order(kind, names[1:])]
    assert item.findtext(_t("Importance")) in ("Normal", "High", "Low")
    assert item.findtext(_t("Sensitivity")) == "Normal"
    assert item.findtext(_t("IsDraft")) == "false"


async def test_an_appointment_says_how_long_it_lasts_when_it_was_stamped_and_who_organizes(
    ews: Fixture,
) -> None:
    _factory, client = ews
    (created,) = await _ews(client).create_pim_item(
        "CalendarItem",
        "<t:Subject>Lunch</t:Subject><t:Start>2026-10-20T10:00:00Z</t:Start>"
        "<t:End>2026-10-20T11:30:00Z</t:End>",
    )
    node = created.find(f".//{_t('ItemId')}")
    assert node is not None
    item_id = node.get("Id") or ""

    item = await _get(client, item_id)
    assert item.findtext(_t("Duration")) == "PT1H30M"
    assert item.findtext(_t("IsResponseRequested")) == "true"  # Exchange's default for an event
    assert item.findtext(_t("IsOrganizer")) == "true"  # a personal event is organized by its owner
    names = _names(item)
    assert names == ["ItemId", *in_schema_order("CalendarItemType", names[1:])]

    old = await _get(client, item_id, version="Exchange2007_SP1")
    assert "IsOrganizer" not in _names(old)  # a 2013 element, not in an older request's Default
    asked = await _get(
        client, item_id, "IdOnly", "calendar:IsOrganizer", version="Exchange2007_SP1"
    )
    assert _names(asked) == ["ItemId", "IsOrganizer"]


@pytest.mark.parametrize(
    ("start", "end", "expected"),
    [
        ("2026-10-20T10:00:00Z", "2026-10-20T10:00:00Z", "PT0S"),
        ("2026-10-20T10:00:00Z", "2026-10-20T10:00:45Z", "PT45S"),
        ("2026-10-20T10:00:00Z", "2026-10-21T10:00:00Z", "P1D"),
        ("2026-10-20T10:00:00Z", "2026-10-22T12:30:00Z", "P2DT2H30M"),
    ],
)
async def test_the_duration_is_an_xs_duration(
    ews: Fixture, start: str, end: str, expected: str
) -> None:
    _factory, client = ews
    (created,) = await _ews(client).create_pim_item(
        "CalendarItem",
        f"<t:Subject>x</t:Subject><t:Start>{start}</t:Start><t:End>{end}</t:End>",
    )
    node = created.find(f".//{_t('ItemId')}")
    assert node is not None

    item = await _get(client, node.get("Id") or "", "IdOnly", "calendar:Duration")

    assert item.findtext(_t("Duration")) == expected


async def test_an_organizer_who_is_somebody_else_is_not_me(ews: Fixture) -> None:
    factory, client = ews
    (created,) = await _ews(client).create_pim_item(
        "CalendarItem",
        "<t:Subject>Theirs</t:Subject><t:Start>2026-10-20T10:00:00Z</t:Start>"
        "<t:End>2026-10-20T11:00:00Z</t:End>",
    )
    node = created.find(f".//{_t('ItemId')}")
    assert node is not None
    with session_scope(factory) as session:
        from pyexchangeserver.ews import fieldmaps
        from pyexchangeserver.store import Item

        item = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
        assert item is not None
        fieldmaps.apply_property_changes(
            item,
            {
                fieldmaps.CALENDAR_ORGANIZER_EMAIL: "carol@remote.example",
                fieldmaps.CALENDAR_ORGANIZER_NAME: "Carol",
            },
        )

    item_element = await _get(client, node.get("Id") or "", "IdOnly", "calendar:IsOrganizer")

    assert item_element.findtext(_t("IsOrganizer")) == "false"


# --------------------------------------------------------------------------- #
# The Interop flows (MS-OXWSMSG S02_TC01, MS-OXWSCORE S04_TC21's DisplayTo / DisplayCc)
# --------------------------------------------------------------------------- #


async def test_msg_s02_tc01_the_display_to_of_an_updated_draft(ews: Fixture) -> None:
    """Create a draft To Recipient1, UpdateItem its ToRecipients to Recipient2 (an address only),
    GetItem AllProperties: DisplayTo is Recipient2's name, which the directory knows."""
    factory, client = ews
    with session_scope(factory) as session:
        create_user(
            session, "msoxwsmsg_user02@pyexchange.test", "pw", display_name="msoxwsmsg_user02"
        )
        create_user(
            session, "msoxwsmsg_user03@pyexchange.test", "pw", display_name="msoxwsmsg_user03"
        )
    ews_client = _ews(client)
    created = await ews_client.call(
        '<m:CreateItem MessageDisposition="SaveOnly"><m:SavedItemFolderId>'
        '<t:DistinguishedFolderId Id="drafts"/></m:SavedItemFolderId><m:Items><t:Message>'
        "<t:Subject>S02</t:Subject><t:ToRecipients><t:Mailbox>"
        "<t:EmailAddress>msoxwsmsg_user02@pyexchange.test</t:EmailAddress></t:Mailbox>"
        "</t:ToRecipients></t:Message></m:Items></m:CreateItem>"
    )
    node = created.find(f".//{_t('ItemId')}")
    assert node is not None
    item_id, change_key = node.get("Id") or "", node.get("ChangeKey") or ""

    updated = await ews_client.call(
        '<m:UpdateItem MessageDisposition="SaveOnly" ConflictResolution="AutoResolve">'
        f'<m:ItemChanges><t:ItemChange><t:ItemId Id="{item_id}" ChangeKey="{change_key}"/>'
        '<t:Updates><t:SetItemField><t:FieldURI FieldURI="message:ToRecipients"/><t:Message>'
        "<t:ToRecipients><t:Mailbox><t:EmailAddress>msoxwsmsg_user03@pyexchange.test"
        "</t:EmailAddress></t:Mailbox></t:ToRecipients></t:Message></t:SetItemField></t:Updates>"
        "</t:ItemChange></m:ItemChanges></m:UpdateItem>"
    )
    (message,) = updated.findall(f"{_m('ResponseMessages')}/{_m('UpdateItemResponseMessage')}")
    assert message.get("ResponseClass") == "Success"

    # the suite reads the item back with the id and change key the CREATE answered
    item = await _get(client, item_id)
    assert (item.findtext(_t("DisplayTo")) or "").lower() == "msoxwsmsg_user03"


async def test_display_to_and_cc_keep_the_order_the_recipients_were_given_in(ews: Fixture) -> None:
    """MS-OXWSCORE S04_TC21: To = [user1, user2], Cc = [user2, user1] read back as
    "user1; user2" and "user2; user1"."""
    factory, client = ews
    with session_scope(factory) as session:
        create_user(
            session, "msoxwscore_user01@pyexchange.test", "pw", display_name="msoxwscore_user01"
        )
        create_user(
            session, "msoxwscore_user02@pyexchange.test", "pw", display_name="msoxwscore_user02"
        )
    one, two = "msoxwscore_user01@pyexchange.test", "msoxwscore_user02@pyexchange.test"

    def box(address: str) -> str:
        return f"<t:Mailbox><t:EmailAddress>{address}</t:EmailAddress></t:Mailbox>"

    created = await _ews(client).call(
        '<m:CreateItem MessageDisposition="SaveOnly"><m:SavedItemFolderId>'
        '<t:DistinguishedFolderId Id="inbox"/></m:SavedItemFolderId><m:Items><t:Message>'
        f"<t:Subject>S04</t:Subject><t:ToRecipients>{box(one)}{box(two)}</t:ToRecipients>"
        f"<t:CcRecipients>{box(two)}{box(one)}</t:CcRecipients></t:Message></m:Items></m:CreateItem>"
    )
    node = created.find(f".//{_t('ItemId')}")
    assert node is not None

    item = await _get(client, node.get("Id") or "")

    assert (item.findtext(_t("DisplayTo")) or "").upper() == "MSOXWSCORE_USER01; MSOXWSCORE_USER02"
    assert (item.findtext(_t("DisplayCc")) or "").upper() == "MSOXWSCORE_USER02; MSOXWSCORE_USER01"
