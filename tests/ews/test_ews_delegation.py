"""EWS delegation — M3: ExchangeImpersonation effective-mailbox retargeting.

No MS-OXWSDLGM Interop suite ships, so these pytest cases are the gate for the
impersonation path: an authorized ExchangeImpersonation header runs the whole
request against the target mailbox; an unauthorized one is refused with
ErrorImpersonateUserDenied.
"""

from __future__ import annotations

import base64
from collections.abc import AsyncIterator
from email import message_from_bytes
from email.policy import default as default_policy
from email.utils import parseaddr
from pathlib import Path
from xml.etree.ElementTree import Element, fromstring

import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.ews.folders import decode_folder_id
from pyexchangeserver.ews.items import encode_item_id
from pyexchangeserver.ews.soap import NS_M, NS_T, build_request_envelope
from pyexchangeserver.ews.transport import EWS_PATH, build_ews_app
from pyexchangeserver.store import (
    Item,
    OutboundMessage,
    SpecialFolder,
    User,
    create_db_engine,
    create_session_factory,
    create_user,
    get_folder_permission,
    init_schema,
    session_scope,
    set_delegate,
)
from pyexchangeserver.store.service import folder_by_role

Fixture = tuple[sessionmaker[Session], TestClient]

GET_INBOX = (
    "<m:GetFolder>"
    "<m:FolderShape><t:BaseShape>IdOnly</t:BaseShape></m:FolderShape>"
    '<m:FolderIds><t:DistinguishedFolderId Id="inbox"/></m:FolderIds>'
    "</m:GetFolder>"
)


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'deleg.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        boss = create_user(session, "boss@example.com", "pw")
        asst = create_user(session, "asst@example.com", "pw")
        carol = create_user(session, "carol@example.com", "pw")
        create_user(session, "dave@example.com", "pw")  # a plain user for DLGM tests
        session.flush()
        assert boss.mailbox is not None
        # asst may fully impersonate boss and send on his behalf; carol is a
        # delegate but may do neither.
        set_delegate(session, boss.mailbox, asst, can_impersonate=True)
        set_delegate(session, boss.mailbox, carol, can_impersonate=False, can_send_on_behalf=False)
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _m(local: str) -> str:
    return f"{{{NS_M}}}{local}"


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


def _require(element: Element | None) -> Element:
    assert element is not None
    return element


def _mailbox_id(factory: sessionmaker[Session], address: str) -> int:
    with session_scope(factory) as session:
        user = session.scalar(select(User).where(User.primary_address == address))
        assert user is not None and user.mailbox is not None
        return user.mailbox.id


async def _post(
    client: TestClient,
    body_xml: str,
    *,
    user: str = "asst@example.com",
    password: str = "pw",
    impersonate: str | None = None,
) -> tuple[int, Element]:
    envelope = build_request_envelope(body_xml, impersonate=impersonate)
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    response = await client.post(
        EWS_PATH,
        data=envelope.encode("utf-8"),
        headers={"Content-Type": "text/xml", "Authorization": f"Basic {token}"},
    )
    return response.status, fromstring(await response.read())


def _returned_folder_mailbox_id(root: Element) -> int:
    """The mailbox_id embedded in the returned folder's opaque FolderId."""
    folder_id = root.find(f".//{_t('FolderId')}")
    assert folder_id is not None, "no FolderId in response"
    decoded = decode_folder_id(folder_id.get("Id", ""))
    assert decoded is not None
    return decoded[0]


async def test_authorized_impersonation_targets_the_grantor_mailbox(ews: Fixture) -> None:
    factory, client = ews
    boss_id = _mailbox_id(factory, "boss@example.com")
    asst_id = _mailbox_id(factory, "asst@example.com")
    assert boss_id != asst_id

    # No header: the request runs against the authenticated principal's own mailbox.
    status, own = await _post(client, GET_INBOX)
    assert status == 200
    assert _returned_folder_mailbox_id(own) == asst_id

    # Impersonating boss (asst holds can_impersonate): the SAME GetItem runs against
    # boss's mailbox, returning boss's Inbox FolderId.
    status, impersonated = await _post(client, GET_INBOX, impersonate="boss@example.com")
    assert status == 200
    assert _returned_folder_mailbox_id(impersonated) == boss_id


async def test_impersonation_without_a_grant_is_denied(ews: Fixture) -> None:
    """asst has no grant on carol -> ErrorImpersonateUserDenied."""
    _factory, client = ews
    status, root = await _post(client, GET_INBOX, impersonate="carol@example.com")
    assert status == 500
    # faultstring is unqualified; find it by local name.
    text = next((e.text for e in root.iter() if e.tag.endswith("faultstring")), "")
    assert "ErrorImpersonateUserDenied" in (text or "")


async def test_impersonation_without_can_impersonate_is_denied(ews: Fixture) -> None:
    """carol is a delegate of boss but the grant lacks can_impersonate."""
    _factory, client = ews
    status, root = await _post(
        client, GET_INBOX, user="carol@example.com", impersonate="boss@example.com"
    )
    assert status == 500
    text = next((e.text for e in root.iter() if e.tag.endswith("faultstring")), "")
    assert "ErrorImpersonateUserDenied" in (text or "")


async def test_impersonating_self_is_allowed(ews: Fixture) -> None:
    factory, client = ews
    asst_id = _mailbox_id(factory, "asst@example.com")
    status, root = await _post(client, GET_INBOX, impersonate="asst@example.com")
    assert status == 200
    assert _returned_folder_mailbox_id(root) == asst_id


async def test_impersonating_unknown_address_is_denied(ews: Fixture) -> None:
    _factory, client = ews
    status, root = await _post(client, GET_INBOX, impersonate="ghost@example.com")
    assert status == 500
    text = next((e.text for e in root.iter() if e.tag.endswith("faultstring")), "")
    assert "ErrorImpersonateUserDenied" in (text or "")


# --------------------------------------------------------------------------- #
# Send-on-behalf (M5): From = represented owner, Sender = the actual submitter
# --------------------------------------------------------------------------- #


def _create_message(from_address: str | None) -> str:
    from_xml = (
        f"<t:From><t:Mailbox><t:EmailAddress>{from_address}</t:EmailAddress></t:Mailbox></t:From>"
        if from_address is not None
        else ""
    )
    return (
        '<m:CreateItem MessageDisposition="SaveOnly">'
        "<m:Items><t:Message>"
        "<t:Subject>on behalf</t:Subject>"
        '<t:Body BodyType="Text">hi</t:Body>'
        "<t:ToRecipients><t:Mailbox><t:EmailAddress>dest@example.com</t:EmailAddress>"
        "</t:Mailbox></t:ToRecipients>"
        f"{from_xml}"
        "</t:Message></m:Items></m:CreateItem>"
    )


def _get_item(item_id: str) -> str:
    return (
        "<m:GetItem>"
        "<m:ItemShape><t:BaseShape>Default</t:BaseShape></m:ItemShape>"
        f'<m:ItemIds><t:ItemId Id="{item_id}"/></m:ItemIds>'
        "</m:GetItem>"
    )


def _created_id(root: Element) -> str:
    item_id = root.find(f".//{_t('ItemId')}")
    assert item_id is not None
    return item_id.get("Id", "")


def _mailbox_address_in(root: Element, tag: str) -> str | None:
    el = root.find(f".//{_t(tag)}")
    if el is None:
        return None
    email = el.find(f".//{_t('EmailAddress')}")
    return email.text if email is not None else None


def _response_message(root: Element) -> Element:
    message = root.find(f".//{_m('CreateItemResponseMessage')}")
    assert message is not None, "no CreateItemResponseMessage"
    return message


async def test_send_on_behalf_stamps_from_and_sender(ews: Fixture) -> None:
    """asst (can_send_on_behalf) sends From=boss -> From=boss, Sender=asst."""
    _factory, client = ews
    status, created = await _post(client, _create_message("boss@example.com"))
    assert status == 200
    assert _response_message(created).get("ResponseClass") == "Success"

    _status, got = await _post(client, _get_item(_created_id(created)))
    assert _mailbox_address_in(got, "From") == "boss@example.com"
    assert _mailbox_address_in(got, "Sender") == "asst@example.com"


async def test_send_from_own_address_has_no_sender(ews: Fixture) -> None:
    _factory, client = ews
    status, created = await _post(client, _create_message("asst@example.com"))
    assert status == 200
    _status, got = await _post(client, _get_item(_created_id(created)))
    assert _mailbox_address_in(got, "From") == "asst@example.com"
    # an ordinary send: Sender is who it is from (Exchange sends both) -- not a DISTINCT one
    assert _mailbox_address_in(got, "Sender") == "asst@example.com"


def _send_and_save(from_address: str, subject: str) -> str:
    return (
        '<m:CreateItem MessageDisposition="SendAndSaveCopy">'
        "<m:Items><t:Message>"
        f"<t:Subject>{subject}</t:Subject>"
        '<t:Body BodyType="Text">hi</t:Body>'
        "<t:ToRecipients><t:Mailbox><t:EmailAddress>dave@example.com</t:EmailAddress>"
        "</t:Mailbox></t:ToRecipients>"
        f"<t:From><t:Mailbox><t:EmailAddress>{from_address}</t:EmailAddress></t:Mailbox></t:From>"
        "</t:Message></m:Items></m:CreateItem>"
    )


def _sent_subjects(factory: sessionmaker[Session], address: str) -> list[str]:
    from pyexchangeserver.store import Item, SpecialFolder
    from pyexchangeserver.store.service import folder_by_role

    with session_scope(factory) as store:
        user = store.scalar(select(User).where(User.primary_address == address))
        assert user is not None and user.mailbox is not None
        sent = folder_by_role(store, user.mailbox.id, SpecialFolder.SENT)
        assert sent is not None
        return [
            i.subject or "" for i in store.scalars(select(Item).where(Item.folder_id == sent.id))
        ]


async def test_send_on_behalf_sent_copy_goes_to_owners_sent_items(ews: Fixture) -> None:
    """asst sends SendAndSaveCopy From=boss -> the Sent copy files into BOSS's Sent
    Items (represented owner), NOT the delegate asst's (locked §4.8)."""
    factory, client = ews
    status, created = await _post(client, _send_and_save("boss@example.com", "obo-sent"))
    assert status == 200
    assert _response_message(created).get("ResponseClass") == "Success"

    assert "obo-sent" in _sent_subjects(factory, "boss@example.com")
    assert "obo-sent" not in _sent_subjects(factory, "asst@example.com")


async def test_ordinary_send_and_save_copy_goes_to_own_sent_items(ews: Fixture) -> None:
    """A plain send (From=self) still files the copy into the sender's own Sent."""
    factory, client = ews
    status, _created = await _post(client, _send_and_save("asst@example.com", "own-sent"))
    assert status == 200
    assert "own-sent" in _sent_subjects(factory, "asst@example.com")


async def test_send_as_an_ungranted_mailbox_is_denied(ews: Fixture) -> None:
    """asst holds a grant on boss but not on carol -> ErrorSendAsDenied (anti-spoof)."""
    _factory, client = ews
    _status, root = await _post(client, _create_message("carol@example.com"))
    message = _response_message(root)
    assert message.get("ResponseClass") == "Error"
    code = message.find(_m("ResponseCode"))
    assert code is not None and code.text == "ErrorSendAsDenied"


async def test_delegate_without_send_on_behalf_is_denied(ews: Fixture) -> None:
    """carol is a delegate of boss but the grant denies send-on-behalf."""
    _factory, client = ews
    _status, root = await _post(
        client, _create_message("boss@example.com"), user="carol@example.com"
    )
    message = _response_message(root)
    assert message.get("ResponseClass") == "Error"
    code = message.find(_m("ResponseCode"))
    assert code is not None and code.text == "ErrorSendAsDenied"


# --------------------------------------------------------------------------- #
# Raw t:MimeContent submit path — the EWS anti-spoof parity gate (ITEM 12).
# The structured t:From compose path validates identity as it builds the MIME,
# but a raw t:MimeContent From bypasses that, so the SendOnly/SendAndSaveCopy
# submit dispositions run the same send_identity gate over the raw bytes.
# --------------------------------------------------------------------------- #


def _mime_create(from_header: str, *, disposition: str = "SendAndSaveCopy") -> str:
    raw = (
        f"From: {from_header}\r\nTo: dave@example.com\r\nSubject: raw mime\r\n\r\nbody\r\n"
    ).encode()
    b64 = base64.b64encode(raw).decode("ascii")
    return (
        f'<m:CreateItem MessageDisposition="{disposition}">'
        "<m:Items><t:Message>"
        f"<t:MimeContent>{b64}</t:MimeContent>"
        "</t:Message></m:Items></m:CreateItem>"
    )


async def test_raw_mime_forged_from_is_send_as_denied(ews: Fixture) -> None:
    """asst submits raw MimeContent forging From=carol (no grant) -> ErrorSendAsDenied,
    and nothing is queued for relay (the anti-spoof gate rejects before submit)."""
    factory, client = ews
    status, root = await _post(client, _mime_create("carol@example.com"))
    assert status == 200
    message = _response_message(root)
    assert message.get("ResponseClass") == "Error"
    code = message.find(_m("ResponseCode"))
    assert code is not None and code.text == "ErrorSendAsDenied"
    with session_scope(factory) as session:
        assert session.scalar(select(OutboundMessage)) is None


def _delivered_wire(factory: sessionmaker[Session], address: str) -> bytes:
    """The one message in ``address``'s Inbox, as it was delivered: the wire bytes of a send whose
    recipients are all here. It relays nothing, and its outbound row is the record of the send with
    no copy of the message; the bytes are the recipient's copy."""
    with session_scope(factory) as session:
        user = session.scalar(select(User).where(User.primary_address == address))
        assert user is not None and user.mailbox is not None
        inbox = folder_by_role(session, user.mailbox.id, SpecialFolder.INBOX)
        assert inbox is not None
        (item,) = session.scalars(select(Item).where(Item.folder_id == inbox.id)).all()
        assert item.mime_blob is not None
        return item.mime_blob


async def test_raw_mime_own_from_relays_with_no_sender(ews: Fixture) -> None:
    """A legitimate same-identity raw-MIME send is unchanged: From preserved, no
    Sender added (the interop success path must not be disturbed)."""
    factory, client = ews
    status, root = await _post(client, _mime_create("asst@example.com", disposition="SendOnly"))
    assert status == 200
    assert _response_message(root).get("ResponseClass") == "Success"
    with session_scope(factory) as session:
        queued = session.scalar(select(OutboundMessage))
        assert queued is not None and queued.mime_blob == b""  # (dave is here: nothing to relay)
    wire = message_from_bytes(_delivered_wire(factory, "dave@example.com"), policy=default_policy)
    assert parseaddr(wire["From"])[1] == "asst@example.com"
    assert wire["Sender"] is None


async def test_raw_mime_send_on_behalf_forces_sender(ews: Fixture) -> None:
    """asst (can_send_on_behalf on boss) submits raw MimeContent From=boss -> allowed
    with From=boss and Sender=asst forced onto the relayed bytes ([MS-OXWSDLGM])."""
    factory, client = ews
    status, root = await _post(client, _mime_create("boss@example.com"))
    assert status == 200
    assert _response_message(root).get("ResponseClass") == "Success"
    with session_scope(factory) as session:
        queued = session.scalar(select(OutboundMessage))
        assert queued is not None and queued.mime_blob == b""  # (dave is here: nothing to relay)
    wire = message_from_bytes(_delivered_wire(factory, "dave@example.com"), policy=default_policy)
    assert parseaddr(wire["From"])[1] == "boss@example.com"
    assert parseaddr(wire["Sender"])[1] == "asst@example.com"


# --------------------------------------------------------------------------- #
# Non-impersonated <t:Mailbox> targeting authorized by the folder ACL
# --------------------------------------------------------------------------- #


def _seed_calendar_and_grant(factory: sessionmaker[Session], grantee: str, role: str) -> None:
    from datetime import UTC, datetime

    from pyexchangeserver.store import SpecialFolder, create_item, set_folder_permission
    from pyexchangeserver.store.service import folder_by_role

    with session_scope(factory) as store:
        boss = store.scalar(select(User).where(User.primary_address == "boss@example.com"))
        assert boss is not None and boss.mailbox is not None
        calendar = folder_by_role(store, boss.mailbox.id, SpecialFolder.CALENDAR)
        assert calendar is not None
        create_item(
            store,
            folder=calendar,
            message_class="IPM.Appointment",
            subject="boss-appt",
            date_received=datetime.now(UTC),
        )
        set_folder_permission(store, calendar, role, grantee.lower())


def _find_calendar(owner: str, shape: str = "IdOnly") -> str:
    return (
        '<m:FindItem Traversal="Shallow">'
        f"<m:ItemShape><t:BaseShape>{shape}</t:BaseShape></m:ItemShape>"
        "<m:ParentFolderIds>"
        '<t:DistinguishedFolderId Id="calendar">'
        f"<t:Mailbox><t:EmailAddress>{owner}</t:EmailAddress></t:Mailbox>"
        "</t:DistinguishedFolderId>"
        "</m:ParentFolderIds></m:FindItem>"
    )


def _seed_private_appt(factory: sessionmaker[Session], subject: str) -> None:
    from datetime import UTC, datetime

    from pyexchangeserver.store import (
        ItemProperty,
        SpecialFolder,
        create_item,
        set_folder_permission,
    )
    from pyexchangeserver.store.service import folder_by_role

    with session_scope(factory) as store:
        boss = store.scalar(select(User).where(User.primary_address == "boss@example.com"))
        assert boss is not None and boss.mailbox is not None
        calendar = folder_by_role(store, boss.mailbox.id, SpecialFolder.CALENDAR)
        assert calendar is not None
        create_item(
            store,
            folder=calendar,
            message_class="IPM.Appointment",
            subject=subject,
            date_received=datetime.now(UTC),
            properties=[
                ItemProperty(prop_key="eas:Calendar:Sensitivity", prop_type=0x1F, value_text="2")
            ],
        )
        set_folder_permission(store, calendar, "Reviewer", "asst@example.com")


async def test_private_item_masked_for_delegate_without_view_private(ews: Fixture) -> None:
    """asst has Reviewer on boss's Calendar but the grant lacks ViewPrivateItems ->
    a private appointment reads back masked."""
    factory, client = ews
    _seed_private_appt(factory, "Secret 1:1")
    status, root = await _post(client, _find_calendar("boss@example.com", shape="Default"))
    assert status == 200
    subject = root.find(f".//{_t('Subject')}")
    assert subject is not None and subject.text == "Private Appointment"


async def test_grantee_without_view_private_cannot_change_or_delete_a_private_item(
    ews: Fixture,
) -> None:
    """ews-update-1: an Editor shown only the stub may not unmask the item by rewriting its
    Sensitivity, nor edit or delete it."""
    from pyexchangeserver.store import set_folder_permission
    from pyexchangeserver.store.service import folder_by_role

    factory, client = ews
    _seed_private_appt(factory, "Secret 1:1")
    with session_scope(factory) as store:
        boss = store.scalar(select(User).where(User.primary_address == "boss@example.com"))
        assert boss is not None and boss.mailbox is not None
        calendar = folder_by_role(store, boss.mailbox.id, SpecialFolder.CALENDAR)
        assert calendar is not None
        set_folder_permission(store, calendar, "Editor", "asst@example.com")
        item = store.scalar(select(Item).where(Item.mailbox_id == boss.mailbox.id))
        assert item is not None
        item_id = encode_item_id(item.mailbox_id, item.mid)
    update = (
        '<m:UpdateItem ConflictResolution="AlwaysOverwrite" '
        'MessageDisposition="SaveOnly" SendMeetingInvitationsOrCancellations="SendToNone">'
        "<m:ItemChanges>"
        f'<t:ItemChange><t:ItemId Id="{item_id}"/><t:Updates><t:SetItemField>'
        '<t:FieldURI FieldURI="item:Sensitivity"/><t:CalendarItem><t:Sensitivity>Normal'
        "</t:Sensitivity></t:CalendarItem></t:SetItemField></t:Updates></t:ItemChange>"
        "</m:ItemChanges></m:UpdateItem>"
    )
    _s, changed = await _post(client, update)
    assert "NoError" not in _delegate_codes(changed)
    delete = (
        '<m:DeleteItem DeleteType="HardDelete" SendMeetingCancellations="SendToNone">'
        f'<m:ItemIds><t:ItemId Id="{item_id}"/></m:ItemIds></m:DeleteItem>'
    )
    _s, deleted = await _post(client, delete)
    assert "NoError" not in _delegate_codes(deleted)
    status, root = await _post(client, _find_calendar("boss@example.com", shape="Default"))
    subject = root.find(f".//{_t('Subject')}")
    assert subject is not None and subject.text == "Private Appointment"


async def test_private_item_visible_to_delegate_with_view_private(ews: Fixture) -> None:
    """With ViewPrivateItems on the grant, the private appointment is shown in full."""
    factory, client = ews
    _seed_private_appt(factory, "Secret 1:1")
    with session_scope(factory) as store:
        boss = store.scalar(select(User).where(User.primary_address == "boss@example.com"))
        asst = store.scalar(select(User).where(User.primary_address == "asst@example.com"))
        assert boss is not None and boss.mailbox is not None and asst is not None
        set_delegate(store, boss.mailbox, asst, view_private_items=True, can_impersonate=True)
    status, root = await _post(client, _find_calendar("boss@example.com", shape="Default"))
    assert status == 200
    subject = root.find(f".//{_t('Subject')}")
    assert subject is not None and subject.text == "Secret 1:1"


async def test_delegate_reads_owner_folder_via_mailbox_targeting(ews: Fixture) -> None:
    """asst (no impersonation) holds Reviewer on boss's Calendar -> a FindItem with
    a <t:Mailbox> target reads boss's calendar, authorized by the folder ACL."""
    factory, client = ews
    _seed_calendar_and_grant(factory, "asst@example.com", "Reviewer")
    status, root = await _post(client, _find_calendar("boss@example.com"))
    assert status == 200
    message = root.find(f".//{_m('FindItemResponseMessage')}")
    assert message is not None and message.get("ResponseClass") == "Success"
    assert len(root.findall(f".//{_t('ItemId')}")) == 1  # sees boss's appointment


async def test_delegate_without_folder_role_cannot_target_owner_folder(ews: Fixture) -> None:
    """carol has no folder ACL on boss's Calendar -> ErrorFolderNotFound (no leak)."""
    factory, client = ews
    _seed_calendar_and_grant(factory, "asst@example.com", "Reviewer")  # asst only, not carol
    status, root = await _post(client, _find_calendar("boss@example.com"), user="carol@example.com")
    assert status == 200
    message = root.find(f".//{_m('FindItemResponseMessage')}")
    assert message is not None and message.get("ResponseClass") == "Error"
    code = message.find(_m("ResponseCode"))
    assert code is not None and code.text == "ErrorFolderNotFound"


# --------------------------------------------------------------------------- #
# [MS-OXWSDLGM] delegate management (M6): Add/Get/Remove/UpdateDelegate
# --------------------------------------------------------------------------- #


def _delegate_user(delegate: str, *, calendar=None, inbox=None, view_private=False, receive=False):
    levels = (("Calendar", calendar), ("Inbox", inbox))
    perms = "".join(
        f"<t:{name}FolderPermissionLevel>{lvl}</t:{name}FolderPermissionLevel>"
        for name, lvl in levels
        if lvl is not None
    )
    perms_xml = f"<t:DelegatePermissions>{perms}</t:DelegatePermissions>" if perms else ""
    return (
        "<t:DelegateUser>"
        f"<t:UserId><t:PrimarySmtpAddress>{delegate}</t:PrimarySmtpAddress></t:UserId>"
        f"{perms_xml}"
        f"<t:ReceiveCopiesOfMeetingMessages>{'true' if receive else 'false'}"
        "</t:ReceiveCopiesOfMeetingMessages>"
        f"<t:ViewPrivateItems>{'true' if view_private else 'false'}</t:ViewPrivateItems>"
        "</t:DelegateUser>"
    )


def _add_delegate(grantor: str, delegate_user_xml: str, *, op="AddDelegate", deliver=None):
    deliver_xml = (
        f"<m:DeliverMeetingRequests>{deliver}</m:DeliverMeetingRequests>" if deliver else ""
    )
    return (
        f"<m:{op}>"
        f"<m:Mailbox><t:EmailAddress>{grantor}</t:EmailAddress></m:Mailbox>"
        f"<m:DelegateUsers>{delegate_user_xml}</m:DelegateUsers>"
        f"{deliver_xml}"
        f"</m:{op}>"
    )


def _get_delegate(grantor: str, *, user: str | None = None):
    user_ids = (
        f"<m:UserIds><t:UserId><t:PrimarySmtpAddress>{user}</t:PrimarySmtpAddress>"
        "</t:UserId></m:UserIds>"
        if user
        else ""
    )
    return (
        '<m:GetDelegate IncludePermissions="true">'
        f"<m:Mailbox><t:EmailAddress>{grantor}</t:EmailAddress></m:Mailbox>"
        f"{user_ids}"
        "</m:GetDelegate>"
    )


def _remove_delegate(grantor: str, delegate: str):
    return (
        "<m:RemoveDelegate>"
        f"<m:Mailbox><t:EmailAddress>{grantor}</t:EmailAddress></m:Mailbox>"
        f"<m:UserIds><t:UserId><t:PrimarySmtpAddress>{delegate}</t:PrimarySmtpAddress>"
        "</t:UserId></m:UserIds>"
        "</m:RemoveDelegate>"
    )


def _level(root: Element, folder: str) -> str | None:
    el = root.find(f".//{_t(folder + 'FolderPermissionLevel')}")
    return el.text if el is not None else None


def _delegate_codes(root: Element) -> list[str]:
    return [c.text or "" for c in root.iter() if c.tag == _m("ResponseCode")]


async def test_add_get_delegate_round_trip(ews: Fixture) -> None:
    _factory, client = ews
    body = _add_delegate(
        "boss@example.com",
        _delegate_user("dave@example.com", calendar="Editor", inbox="Reviewer", view_private=True),
        deliver="DelegatesAndMe",
    )
    status, added = await _post(client, body, user="boss@example.com")
    assert status == 200
    assert _require(added.find(f".//{_t('CalendarFolderPermissionLevel')}")).text == "Editor"
    assert _require(added.find(f".//{_t('InboxFolderPermissionLevel')}")).text == "Reviewer"
    assert _require(added.find(f".//{_t('ViewPrivateItems')}")).text == "true"

    # UserId -> DelegatePermissions -> ReceiveCopies -> ViewPrivateItems order.
    du = _require(added.find(f".//{_m('DelegateUser')}"))
    order = [c.tag.split("}")[-1] for c in du]
    assert order == [
        "UserId",
        "DelegatePermissions",
        "ReceiveCopiesOfMeetingMessages",
        "ViewPrivateItems",
    ]

    _status, got = await _post(
        client, _get_delegate("boss@example.com", user="dave@example.com"), user="boss@example.com"
    )
    assert _level(got, "Calendar") == "Editor"
    assert _level(got, "Inbox") == "Reviewer"
    # GetDelegateResponse appends DeliverMeetingRequests after ResponseMessages.
    assert _require(got.find(f".//{_m('DeliverMeetingRequests')}")).text == "DelegatesAndMe"


async def test_add_delegate_errors(ews: Fixture) -> None:
    _factory, client = ews
    # asst is already a delegate of boss (fixture) -> ErrorDelegateAlreadyExists.
    _s, dup = await _post(
        client,
        _add_delegate("boss@example.com", _delegate_user("asst@example.com")),
        user="boss@example.com",
    )
    assert "ErrorDelegateAlreadyExists" in _delegate_codes(dup)

    # boss cannot delegate to himself.
    _s, self_add = await _post(
        client,
        _add_delegate("boss@example.com", _delegate_user("boss@example.com")),
        user="boss@example.com",
    )
    assert "ErrorDelegateCannotAddOwner" in _delegate_codes(self_add)

    # unknown user.
    _s, ghost = await _post(
        client,
        _add_delegate("boss@example.com", _delegate_user("ghost@example.com")),
        user="boss@example.com",
    )
    assert "ErrorDelegateNoUser" in _delegate_codes(ghost)


async def test_update_then_remove_delegate(ews: Fixture) -> None:
    _factory, client = ews
    await _post(
        client,
        _add_delegate("boss@example.com", _delegate_user("dave@example.com", calendar="Reviewer")),
        user="boss@example.com",
    )
    # UpdateDelegate raises Calendar to Editor.
    await _post(
        client,
        _add_delegate(
            "boss@example.com",
            _delegate_user("dave@example.com", calendar="Editor"),
            op="UpdateDelegate",
        ),
        user="boss@example.com",
    )
    _s, got = await _post(
        client, _get_delegate("boss@example.com", user="dave@example.com"), user="boss@example.com"
    )
    assert _level(got, "Calendar") == "Editor"

    # RemoveDelegate, then GetDelegate no longer lists dave.
    _s, removed = await _post(
        client, _remove_delegate("boss@example.com", "dave@example.com"), user="boss@example.com"
    )
    assert removed.find(f".//{_m('RemoveDelegateResponse')}") is not None
    _s, gone = await _post(
        client, _get_delegate("boss@example.com", user="dave@example.com"), user="boss@example.com"
    )
    assert gone.find(f".//{_m('DelegateUser')}") is None


async def test_remove_delegate_takes_the_delegates_folder_access_with_it(ews: Fixture) -> None:
    """ews-misc-1: the folder ACL rows AddDelegate wrote are what authorise the delegate."""
    factory, client = ews
    await _post(
        client,
        _add_delegate(
            "boss@example.com",
            _delegate_user("dave@example.com", calendar="Editor", inbox="Editor"),
        ),
        user="boss@example.com",
    )
    box = _mailbox_id(factory, "boss@example.com")

    def roles() -> list[str]:
        with session_scope(factory) as session:
            return [
                get_folder_permission(session, folder, "dave@example.com")
                for role in (SpecialFolder.CALENDAR, SpecialFolder.INBOX)
                if (folder := folder_by_role(session, box, role)) is not None
            ]

    assert roles() == ["Editor", "Editor"]
    await _post(
        client, _remove_delegate("boss@example.com", "dave@example.com"), user="boss@example.com"
    )
    assert roles() == ["None", "None"]


async def test_manage_delegates_on_a_mailbox_you_do_not_own_is_denied(ews: Fixture) -> None:
    """asst may impersonate boss but a plain (non-impersonated) DLGM request naming
    boss's mailbox is refused — you manage only your own delegates."""
    _factory, client = ews
    _s, root = await _post(client, _get_delegate("boss@example.com"), user="asst@example.com")
    message = _require(root.find(f".//{_m('GetDelegateResponse')}"))
    assert message.get("ResponseClass") == "Error"


# --------------------------------------------------------------------------- #
# DelegateUser is an m: element; an empty ResponseMessages is omitted
# --------------------------------------------------------------------------- #


async def test_delegate_user_is_in_the_messages_namespace(ews: Fixture) -> None:
    """[MS-OXWSDLGM] declares DelegateUser inside m:DelegateUserResponseMessageType, so it is
    m:DelegateUser (only its children are t:). macOS Calendar's Delegation pane reads it."""
    _factory, client = ews
    body = _add_delegate("boss@example.com", _delegate_user("dave@example.com", calendar="Editor"))
    _s, added = await _post(client, body, user="boss@example.com")

    message = _require(added.find(f".//{_m('DelegateUserResponseMessageType')}"))
    du = _require(message.find(_m("DelegateUser")))
    assert du.find(_t("UserId")) is not None  # the children stay in the types namespace
    assert added.find(f".//{_t('DelegateUser')}") is None

    _s, got = await _post(
        client, _get_delegate("boss@example.com", user="dave@example.com"), user="boss@example.com"
    )
    assert got.find(f".//{_m('DelegateUser')}") is not None
    assert got.find(f".//{_t('DelegateUser')}") is None

    _s, removed = await _post(
        client, _remove_delegate("boss@example.com", "dave@example.com"), user="boss@example.com"
    )
    only_user_id = _require(removed.find(f".//{_m('DelegateUser')}"))
    assert [c.tag.split("}")[-1] for c in only_user_id] == ["UserId"]


async def test_get_delegate_with_no_delegates_omits_response_messages(ews: Fixture) -> None:
    """The schema wants at least one message in m:ResponseMessages, so with none the element is
    left out -- and DeliverMeetingRequests, which follows it, is still there."""
    _factory, client = ews
    _s, got = await _post(client, _get_delegate("carol@example.com"), user="carol@example.com")

    response = _require(got.find(f".//{_m('GetDelegateResponse')}"))
    assert response.get("ResponseClass") == "Success"
    assert response.find(_m("ResponseMessages")) is None
    assert _require(response.find(_m("DeliverMeetingRequests"))).text == "DelegatesOnly"


async def test_a_refused_delegate_request_has_no_empty_response_messages(ews: Fixture) -> None:
    _factory, client = ews
    for body in (
        _get_delegate("boss@example.com"),
        _add_delegate("boss@example.com", _delegate_user("dave@example.com")),
    ):
        _s, root = await _post(client, body, user="asst@example.com")
        response = next(c for c in root.iter() if c.tag.endswith("DelegateResponse"))
        assert response.get("ResponseClass") == "Error"
        assert response.find(_m("ResponseMessages")) is None
