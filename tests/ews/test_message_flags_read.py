"""PidTagMessageFlags (0x0E07) is not an opaque property: macOS Mail marks a calendar item read
by setting its mfRead bit through UpdateItem (it sends no message:IsRead for one), and the
property is served computed from the item ([MS-OXCMSG] 2.2.1.6). Server-made calendar items
start read; meeting request/cancel messages stay mail."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from xml.sax.saxutils import quoteattr

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.content.imip import Party, build_meeting_email, build_vcalendar
from pyexchangeserver.delivery import deliver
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

from .test_ews_item_crud import (
    Fixture,
    _db_item,
    _deliver,
    _make_client,
    _message,
    _single_item,
    _t,
    ews,  # noqa: F401  (the fixture)
)

_ATTENDEE = "alice@example.com"
_ORGANIZER = "carol@remote.example"


def _meeting_mail(*, uid: str, method: str, sequence: int = 0) -> bytes:
    """An iMIP REQUEST/CANCEL from an external organizer to the one local user."""
    organizer = Party(email=_ORGANIZER, name="Carol Organizer")
    guest = Party(email=_ATTENDEE, name="Guest")
    vcalendar = build_vcalendar(
        uid=uid,
        dtstamp="20260801T090000Z",
        dtstart="20260801T150000Z",
        dtend="20260801T160000Z",
        summary="Sprint review",
        organizer=organizer,
        attendees=[guest],
        location="HQ",
        method=method,
        sequence=sequence,
    )
    return build_meeting_email(
        organizer=organizer,
        attendees=[guest],
        subject="Sprint review",
        vcalendar=vcalendar,
        method=method,
    )


_ENVELOPE_ATTRS = (
    'ConflictResolution="AlwaysOverwrite" MessageDisposition="SaveOnly" '
    'SendMeetingInvitationsOrCancellations="SendToNone"'
)


def _uri(tag: str) -> str:
    return f'<t:ExtendedFieldURI PropertyTag="{tag}" PropertyType="Integer"/>'


def _mail_update(item_id: str, tag: str, value: int | str) -> str:
    """The UpdateItem macOS Mail sends to mark a calendar item read (note the t:Message)."""
    return (
        f"<m:UpdateItem {_ENVELOPE_ATTRS}><m:ItemChanges><t:ItemChange>"
        f"<t:ItemId Id={quoteattr(item_id)}/><t:Updates><t:SetItemField>{_uri(tag)}"
        f"<t:Message><t:ExtendedProperty>{_uri(tag)}<t:Value>{value}</t:Value>"
        "</t:ExtendedProperty></t:Message></t:SetItemField></t:Updates></t:ItemChange>"
        "</m:ItemChanges></m:UpdateItem>"
    )


async def _flags(client, item_id: str, tag: str = "0xe07") -> int | None:  # type: ignore[no-untyped-def]
    body = (
        "<m:GetItem><m:ItemShape><t:BaseShape>IdOnly</t:BaseShape><t:AdditionalProperties>"
        f"{_uri(tag)}</t:AdditionalProperties></m:ItemShape>"
        f"<m:ItemIds><t:ItemId Id={quoteattr(item_id)}/></m:ItemIds></m:GetItem>"
    )
    response = await client.call(body)
    (message,) = response.iter(
        "{http://schemas.microsoft.com/exchange/services/2006/messages}GetItemResponseMessage"
    )
    prop = _single_item(message).find(_t("ExtendedProperty"))
    if prop is None:
        return None
    value = prop.find(_t("Value"))
    assert value is not None and value.text is not None
    return int(value.text)


def _filed(factory: sessionmaker[Session], item_id: str, message_class: str) -> None:
    """Move the delivered message into Deleted Items as ``message_class``, unread."""
    with session_scope(factory) as session:
        item = _db_item(session, item_id)
        deleted = session.scalar(
            select(Folder).where(
                Folder.mailbox_id == item.mailbox_id,
                Folder.special_role == SpecialFolder.DELETED.value,
            )
        )
        assert deleted is not None
        item.folder_id = deleted.id
        item.message_class = message_class
        item.is_read = False


def _state(factory: sessionmaker[Session], item_id: str) -> tuple[bool, int, list[str]]:
    with session_scope(factory) as session:
        item = _db_item(session, item_id)
        return item.is_read, item.change_number, [p.prop_key for p in item.properties]


@pytest.mark.asyncio
@pytest.mark.parametrize("tag", ["0x0e07", "0xe07", "0x0E07"])
@pytest.mark.parametrize("message_class", ["IPM.Appointment", "IPM.Note"])
async def test_mails_update_marks_the_item_read_and_unread(
    ews: Fixture,  # noqa: F811
    tag: str,
    message_class: str,
) -> None:
    factory, http = ews
    client = _make_client(http)
    item_id = _deliver(factory, _message("cancelled", "body"))
    _filed(factory, item_id, message_class)
    _, cn_before, _ = _state(factory, item_id)

    response = await client.call(_mail_update(item_id, tag, 1))
    assert "NoError" in {
        el.text
        for el in response.iter(
            "{http://schemas.microsoft.com/exchange/services/2006/messages}ResponseCode"
        )
    }
    is_read, cn_after, keys = _state(factory, item_id)
    assert is_read is True
    assert cn_after > cn_before
    assert not [k for k in keys if "0e07" in k.lower() or "0xe07" in k.lower()]
    assert (await _flags(client, item_id, tag) or 0) & 0x1

    await client.call(_mail_update(item_id, tag, 0))
    is_read, _, keys = _state(factory, item_id)
    assert is_read is False
    assert not [k for k in keys if "e07" in k.lower()]
    assert (await _flags(client, item_id, tag)) is not None
    assert not (await _flags(client, item_id, tag) or 0) & 0x1


@pytest.mark.asyncio
async def test_other_bits_are_ignored_and_a_stale_opaque_row_is_not_served(
    ews: Fixture,  # noqa: F811
) -> None:
    factory, http = ews
    client = _make_client(http)
    item_id = _deliver(factory, _message("s", "b"))
    with session_scope(factory) as session:
        item = _db_item(session, item_id)
        session.add(
            ItemProperty(
                item_id=item.id, prop_key="ews:xprop:||0x0e07||", prop_type=0x1F, value_text="255"
            )
        )
    # an opaque value stored before the fix is ignored: unread, unmodified, no attachment
    assert await _flags(client, item_id) == 0x2
    await client.call(_mail_update(item_id, "0x0e07", 0x8 | 0x10 | 0x1))
    is_read, _, _ = _state(factory, item_id)
    assert is_read is True
    assert await _flags(client, item_id) == 0x1 | 0x2  # 0x8 / 0x10 were not taken


@pytest.mark.asyncio
async def test_served_flags_are_computed(ews: Fixture) -> None:  # noqa: F811
    factory, http = ews
    client = _make_client(http)
    unread = _deliver(factory, _message("unread", "b"))
    read = _deliver(factory, _message("read", "b"))
    draft = _deliver(factory, _message("draft", "b"))
    attached = _deliver(factory, _message("attached", "b"))
    with session_scope(factory) as session:
        _db_item(session, read).is_read = True
        item = _db_item(session, draft)
        drafts = session.scalar(
            select(Folder).where(
                Folder.mailbox_id == item.mailbox_id,
                Folder.special_role == SpecialFolder.DRAFTS.value,
            )
        )
        assert drafts is not None
        item.folder_id = drafts.id
        holder = _db_item(session, attached)
        holder.attachments.append(Attachment(attach_number=0, name="a.txt", size=1))
    assert await _flags(client, unread) == 0x2
    assert await _flags(client, read) == 0x1 | 0x2
    assert await _flags(client, draft) == 0x8
    assert (await _flags(client, attached) or 0) & 0x10


@pytest.mark.asyncio
async def test_delete_item_field_changes_nothing(ews: Fixture) -> None:  # noqa: F811
    factory, http = ews
    client = _make_client(http)
    item_id = _deliver(factory, _message("s", "b"))
    with session_scope(factory) as session:
        _db_item(session, item_id).is_read = True
    body = (
        f"<m:UpdateItem {_ENVELOPE_ATTRS}><m:ItemChanges><t:ItemChange>"
        f"<t:ItemId Id={quoteattr(item_id)}/><t:Updates><t:DeleteItemField>{_uri('0xe07')}"
        "</t:DeleteItemField></t:Updates></t:ItemChange></m:ItemChanges></m:UpdateItem>"
    )
    await client.call(body)
    assert _state(factory, item_id)[0] is True


def test_a_created_item_with_flags_is_read(tmp_path: Path) -> None:
    """create_item defaults: an appointment is read, a message and a meeting message are not."""
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'c.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw")
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        folder = session.scalar(select(Folder).where(Folder.mailbox_id == mailbox.id))
        assert folder is not None
        make: Callable[..., Item] = lambda cls, **kw: create_item(  # noqa: E731
            session, folder=folder, message_class=cls, **kw
        )
        assert make("IPM.Appointment").is_read is True
        assert make("IPM.Appointment.Occurrence").is_read is True
        assert make("IPM.Appointment", is_read=False).is_read is False
        assert make("IPM.Note").is_read is False
        assert make("IPM.Schedule.Meeting.Request").is_read is False


def test_server_made_calendar_items_start_read(tmp_path: Path) -> None:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'm.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, _ATTENDEE, "pw", display_name="Alice Attendee")
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        request = deliver(session, mailbox, _meeting_mail(uid="u1", method="REQUEST"))
        session.flush()
        assert request.message_class.startswith("IPM.Schedule.Meeting")
        assert request.is_read is False  # the meeting request message is mail
        appts = list(session.scalars(select(Item).where(Item.message_class == "IPM.Appointment")))
        assert len(appts) == 1 and appts[0].is_read is True
        appts[0].is_read = False  # a client could have changed it; the cancel marks it in place
        cancel = deliver(session, mailbox, _meeting_mail(uid="u1", method="CANCEL", sequence=1))
        session.flush()
        assert cancel.is_read is False  # the cancellation message is mail
        # (the cancel keeps the calendar item as the cancellation left it; the next REQUEST, for
        # a meeting not yet on the calendar, creates a second appointment, and that one is read)
        deliver(session, mailbox, _meeting_mail(uid="u2", method="REQUEST"))
        session.flush()
        second = [
            a
            for a in session.scalars(select(Item).where(Item.message_class == "IPM.Appointment"))
            if a.id != appts[0].id
        ]
        assert len(second) == 1 and second[0].is_read is True


# --------------------------------------------------------------------------------------------
# CreateItem with PidTagMessageFlags: both paths (``_store_message_properties`` for a t:Message,
# ``_store_extended_properties`` for the PIM items), a Sent Items copy, and the value rules
# --------------------------------------------------------------------------------------------

_M = "http://schemas.microsoft.com/exchange/services/2006/messages"
_BOB = "bob@example.net"


def _flags_property(value: str, tag: str = "0xe07") -> str:
    return f"<t:ExtendedProperty>{_uri(tag)}<t:Value>{value}</t:Value></t:ExtendedProperty>"


def _mime(subject: str) -> str:
    import base64
    from email.message import EmailMessage

    msg = EmailMessage()
    msg["From"] = "Alice Example <alice@example.com>"
    msg["To"] = f"Bob <{_BOB}>"
    msg["Subject"] = subject
    msg["Message-ID"] = f"<{subject.replace(' ', '-')}@example.com>"
    msg.set_content("body")
    return base64.b64encode(msg.as_bytes()).decode()


async def _create(client, disposition: str, folder: str | None, inner: str) -> str:  # type: ignore[no-untyped-def]
    """CreateItem of one element; the answer's ResponseCode."""
    where = (
        f'<m:SavedItemFolderId><t:DistinguishedFolderId Id="{folder}"/></m:SavedItemFolderId>'
        if folder
        else ""
    )
    response = await client.call(
        f'<m:CreateItem MessageDisposition="{disposition}">{where}<m:Items>{inner}</m:Items>'
        "</m:CreateItem>"
    )
    (code,) = (el.text for el in response.iter(f"{{{_M}}}ResponseCode"))
    assert code is not None
    return code


def _find_by_subject(factory: sessionmaker[Session], subject: str) -> Item:
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.subject == subject))
        assert item is not None
        session.expunge(item)
        return item


def _facts(factory: sessionmaker[Session], subject: str) -> tuple[bool, str | None, bool]:
    """(is_read, folder role, IsDraft per the serializer) of the item with ``subject``."""
    from pyexchangeserver.ews.serializers import is_draft

    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.subject == subject))
        assert item is not None
        return item.is_read, item.folder.special_role if item.folder else None, is_draft(item)


@pytest.mark.asyncio
@pytest.mark.parametrize("flags", ["0", "8", "0x8", "1"])
@pytest.mark.parametrize("folder", [None, "sentitems"])
async def test_a_send_and_save_copy_is_read_whatever_flags_the_client_wrote(
    ews: Fixture,  # noqa: F811
    flags: str,
    folder: str | None,
) -> None:
    """M1: the copy a send files is read ([delivery makes a Sent copy so]); mfRead 0 or mfUnsent
    in the t:Message's 0x0E07 does not make it unread."""
    factory, http = ews
    client = _make_client(http)
    subject = f"sent-{flags}-{folder}"
    code = await _create(
        client,
        "SendAndSaveCopy",
        folder,
        f"<t:Message><t:Subject>{subject}</t:Subject><t:ToRecipients><t:Mailbox>"
        f"<t:EmailAddress>{_BOB}</t:EmailAddress></t:Mailbox></t:ToRecipients>"
        f"{_flags_property(flags)}</t:Message>",
    )
    assert code == "NoError"
    is_read, role, draft = _facts(factory, subject)
    assert role == "sentitems" or role == SpecialFolder.SENT.value
    assert is_read is True
    assert draft is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("flags", "draft", "served"),
    [("1", False, 0x3), ("0", False, 0x3), ("9", True, 0x9), (None, True, 0x9)],
)
async def test_mails_sent_items_copy_is_a_sent_message_not_a_draft(
    ews: Fixture,  # noqa: F811
    flags: str | None,
    draft: bool,
    served: int,
) -> None:
    """M3: Mail files the Sent copy as CreateItem SaveOnly into Sent Items with MimeContent and
    0x0E07 = 1; mfUnsent (0x8) comes from the client's flags, and only without them does a save
    outside Drafts count as unsent. The Sent folder keeps the copy read."""
    factory, http = ews
    client = _make_client(http)
    subject = f"mail copy {flags}"
    extra = _flags_property(flags) if flags is not None else ""
    code = await _create(
        client,
        "SaveOnly",
        "sentitems",
        f"<t:Message><t:MimeContent CharacterSet='UTF-8'>{_mime(subject)}</t:MimeContent>"
        f"{extra}</t:Message>",
    )
    assert code == "NoError"
    is_read, role, is_a_draft = _facts(factory, subject)
    assert role == SpecialFolder.SENT.value
    assert is_a_draft is draft
    assert await _flags(client, _item_id(factory, subject)) == served


def _item_id(factory: sessionmaker[Session], subject: str) -> str:
    from pyexchangeserver.ews.items import encode_item_id

    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.subject == subject))
        assert item is not None
        return encode_item_id(item.mailbox_id, item.mid)


@pytest.mark.asyncio
async def test_a_draft_saved_in_drafts_without_flags_is_still_a_draft(
    ews: Fixture,  # noqa: F811
) -> None:
    factory, http = ews
    client = _make_client(http)
    for subject, extra in (("plain draft", ""), ("flagged draft", _flags_property("1"))):
        code = await _create(
            client,
            "SaveOnly",
            "drafts",
            f"<t:Message><t:Subject>{subject}</t:Subject>{extra}</t:Message>",
        )
        assert code == "NoError"
        assert _facts(factory, subject)[2] is True  # Drafts: a draft by its folder


@pytest.mark.asyncio
@pytest.mark.parametrize("is_read_first", [True, False])
@pytest.mark.parametrize(
    ("is_read", "flags", "expected"), [("false", "1", False), ("true", "0", True)]
)
async def test_an_explicit_is_read_beats_the_flags_at_create_whatever_the_order(
    ews: Fixture,  # noqa: F811
    is_read_first: bool,
    is_read: str,
    flags: str,
    expected: bool,
) -> None:
    """L1: t:IsRead wins over 0x0E07's mfRead at CreateItem (UpdateItem's last directive wins)."""
    factory, http = ews
    client = _make_client(http)
    subject = f"explicit-{is_read}-{is_read_first}"
    read_xml = f"<t:IsRead>{is_read}</t:IsRead>"
    flag_xml = _flags_property(flags)
    ordered = read_xml + flag_xml if is_read_first else flag_xml + read_xml
    # (the schema puts IsRead after the extended properties; the server must not rely on either)
    code = await _create(
        client,
        "SaveOnly",
        "inbox",
        f"<t:Message><t:Subject>{subject}</t:Subject>{ordered}</t:Message>",
    )
    assert code == "NoError"
    assert _facts(factory, subject)[0] is expected


@pytest.mark.asyncio
async def test_the_flags_alone_set_the_read_state_at_create(ews: Fixture) -> None:  # noqa: F811
    factory, http = ews
    client = _make_client(http)
    for subject, flags, expected in (("f-read", "1", True), ("f-unread", "0", False)):
        await _create(
            client,
            "SaveOnly",
            "inbox",
            f"<t:Message><t:Subject>{subject}</t:Subject>{_flags_property(flags)}</t:Message>",
        )
        assert _facts(factory, subject)[0] is expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("element", "flags", "expected"),
    [
        ("CalendarItem", "0", False),
        ("CalendarItem", "1", True),
        ("CalendarItem", None, True),
        ("Contact", "1", True),
        ("Contact", None, False),
        ("Task", "1", True),
    ],
)
async def test_the_pim_create_path_takes_mfread_from_the_flags(
    ews: Fixture,  # noqa: F811
    element: str,
    flags: str | None,
    expected: bool,
) -> None:
    """The ``_store_extended_properties`` path: a CalendarItem starts read, a Contact or Task
    unread, and a 0x0E07 sets it either way."""
    factory, http = ews
    client = _make_client(http)
    subject = f"pim-{element}-{flags}"
    extra = _flags_property(flags) if flags is not None else ""
    start = (
        "<t:Start>2026-08-01T09:00:00Z</t:Start><t:End>2026-08-01T10:00:00Z</t:End>"
        if element == "CalendarItem"
        else ""
    )
    name = "<t:FileAs>x</t:FileAs>" if element == "Contact" else ""
    tag = "Subject" if element != "Contact" else "DisplayName"
    code = await _create(
        client,
        "SaveOnly",
        None,
        f"<t:{element}><t:{tag}>{subject}</t:{tag}>{extra}{start}{name}</t:{element}>",
    )
    assert code == "NoError", code
    with session_scope(factory) as session:
        item = session.scalar(
            select(Item).where(
                Item.message_class.like(
                    f"IPM.{'Appointment' if element == 'CalendarItem' else element}%"
                )
            )
        )
        assert item is not None
        assert item.is_read is expected
        assert not [p for p in item.properties if "e07" in p.prop_key.lower()]


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["01", " 1 ", "0x1", "0X9", "9"])
async def test_a_padded_or_hex_value_parses_at_create_and_update(
    ews: Fixture,  # noqa: F811
    value: str,
) -> None:
    """L2: ``01`` is a valid xs:int; hex still works."""
    factory, http = ews
    client = _make_client(http)
    subject = f"v-{value.strip()}"
    await _create(
        client,
        "SaveOnly",
        "inbox",
        f"<t:Message><t:Subject>{subject}</t:Subject>{_flags_property(value)}</t:Message>",
    )
    assert _facts(factory, subject)[0] is True
    item_id = _deliver(factory, _message(f"u-{value.strip()}", "b"))
    response = await client.call(_mail_update(item_id, "0xe07", value))
    assert "NoError" in {el.text for el in response.iter(f"{{{_M}}}ResponseCode")}
    assert _state(factory, item_id)[0] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["", "1.0", "abc", "0xzz"])
async def test_a_value_that_is_no_integer_is_ignored_at_create_and_refused_at_update(
    ews: Fixture,  # noqa: F811
    value: str,
) -> None:
    """L2: CreateItem ignores an unparseable 0x0E07 (a refusal would fail a send): NoError, the
    item is created as if the property were absent, nothing is stored. UpdateItem still answers
    ErrorInvalidPropertySet."""
    factory, http = ews
    client = _make_client(http)
    message = f"<t:Message><t:Subject>odd flags</t:Subject>{_flags_property(value)}</t:Message>"
    assert await _create(client, "SaveOnly", "inbox", message) == "NoError"
    is_read, role, draft = _facts(factory, "odd flags")
    # as if absent: a SaveOnly outside Drafts without 0x0E07 is unsent, and unread
    assert (is_read, draft) == (False, True) and role == SpecialFolder.INBOX.value
    appointment = (
        "<t:CalendarItem><t:Subject>odd flags cal</t:Subject>"
        f"{_flags_property(value)}</t:CalendarItem>"
    )
    assert await _create(client, "SaveOnly", None, appointment) == "NoError"
    assert _facts(factory, "odd flags cal")[0] is True  # the calendar default stands
    sent = (
        "<t:Message><t:Subject>odd sent</t:Subject><t:ToRecipients><t:Mailbox>"
        f"<t:EmailAddress>{_BOB}</t:EmailAddress></t:Mailbox></t:ToRecipients>"
        f"{_flags_property(value)}</t:Message>"
    )
    assert await _create(client, "SendAndSaveCopy", None, sent) == "NoError"
    assert _facts(factory, "odd sent")[0] is True
    with session_scope(factory) as session:
        for item in session.scalars(select(Item).where(Item.subject.like("odd %"))):
            assert not [p for p in item.properties if "e07" in p.prop_key.lower()]
    item_id = _deliver(factory, _message("upd bad", "b"))
    response = await client.call(_mail_update(item_id, "0xe07", value))
    assert "ErrorInvalidPropertySet" in {el.text for el in response.iter(f"{{{_M}}}ResponseCode")}


@pytest.mark.asyncio
async def test_submitted_and_associated_bits_are_computed(ews: Fixture) -> None:  # noqa: F811
    """L4: mfSubmitted for an item in the Outbox (as t:IsSubmitted), mfFAI for an associated one."""
    factory, http = ews
    client = _make_client(http)
    outbound = _deliver(factory, _message("outbound", "b"))
    config = _deliver(factory, _message("fai", "b"))
    with session_scope(factory) as session:
        item = _db_item(session, outbound)
        outbox = session.scalar(
            select(Folder).where(
                Folder.mailbox_id == item.mailbox_id,
                Folder.special_role == SpecialFolder.OUTBOX.value,
            )
        )
        assert outbox is not None
        item.folder_id = outbox.id
        _db_item(session, config).is_associated = True
    value = await _flags(client, outbound)
    assert value is not None and value & 0x4 and not value & 0x40
    value = await _flags(client, config)
    assert value is not None and value & 0x40 and not value & 0x4


def test_the_appointment_default_ignores_the_case_of_the_class(tmp_path: Path) -> None:
    """L5: message classes are case-insensitive ([MS-OXCMSG])."""
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'case.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw")
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        folder = session.scalar(select(Folder).where(Folder.mailbox_id == mailbox.id))
        assert folder is not None
        for cls, read in (
            ("ipm.appointment", True),
            ("IPM.APPOINTMENT.Occurrence", True),
            ("ipm.appointmentx", False),
            ("IPM.Note", False),
        ):
            assert create_item(session, folder=folder, message_class=cls).is_read is read
