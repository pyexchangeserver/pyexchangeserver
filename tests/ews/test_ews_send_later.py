"""EWS and the deferred-send time (``PidTagDeferredSendTime``, 0x3FEF): a message that carries a
time in the future is held in the Outbox and sent then, by the queue send later uses
(``scheduledsend``; ``docs/send-later.md``). SendItem, UpdateItem and CreateItem are covered, and
the refusals; the release itself is ``tests/sending/test_send_later.py``."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy import insert, select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver import scheduledsend as ss
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.operations.deferral import defer_instead, deferred_time_in_request
from pyexchangeserver.ews.operations.sending import SendRefusedError
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.slotsteps import run_blocking
from pyexchangeserver.store import (
    Item,
    Mailbox,
    OutboundMessage,
    OutboundState,
    SpecialFolder,
    create_user,
    session_scope,
    set_folder_permission,
    user_by_address,
)
from pyexchangeserver.store.service import folder_by_role

from .test_ews_sendpath import (
    OWNER,
    Fixture,
    body_field,
    code_of,
    draft_for,
    draft_mime,
    envelopes,
    folder_subjects,
    item_id_of,
    mailboxes,
    make_client,
    set_field,
    subject_field,
    update,
)
from .test_ews_sendpath import ews as ews  # noqa: F401 - the fixture


def stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def in_hours(hours: float) -> datetime:
    return (datetime.now(UTC) + timedelta(hours=hours)).replace(microsecond=0)


def deferred_property(moment: datetime, tag: str = "0x3FEF") -> str:
    return (
        f'<t:ExtendedProperty><t:ExtendedFieldURI PropertyTag="{tag}" PropertyType="SystemTime"/>'
        f"<t:Value>{stamp(moment)}</t:Value></t:ExtendedProperty>"
    )


def message_xml(subject: str, moment: datetime | None, *, to: str = "carol@example.com") -> str:
    extra = deferred_property(moment) if moment is not None else ""
    return (
        f'<t:Message><t:Subject>{subject}</t:Subject><t:Body BodyType="Text">text</t:Body>'
        f"{extra}<t:ToRecipients><t:Mailbox><t:EmailAddress>{to}</t:EmailAddress></t:Mailbox>"
        "</t:ToRecipients></t:Message>"
    )


def create_body(disposition: str, subject: str, moment: datetime | None, folder: str = "") -> str:
    saved = (
        f'<m:SavedItemFolderId><t:DistinguishedFolderId Id="{folder}"/></m:SavedItemFolderId>'
        if folder
        else ""
    )
    return (
        f'<m:CreateItem MessageDisposition="{disposition}">{saved}'
        f"<m:Items>{message_xml(subject, moment)}</m:Items></m:CreateItem>"
    )


async def create(c, disposition: str, subject: str, moment, folder: str = "") -> Any:  # noqa: ANN001
    response = await c.call(create_body(disposition, subject, moment, folder))
    (message,) = response.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}CreateItemResponseMessage")
    return message


def rows(factory: sessionmaker[Session]) -> list[OutboundMessage]:
    with session_scope(factory) as session:
        found = list(session.scalars(select(OutboundMessage).order_by(OutboundMessage.id)))
        session.expunge_all()
        return found


def release(factory: sessionmaker[Session], row_id: int, when: datetime) -> str:
    return run_blocking(ss.release_steps(factory, factory, row_id, now=when))


# --------------------------------------------------------------------------- #
# CreateItem
# --------------------------------------------------------------------------- #


async def test_create_item_send_and_save_copy_with_a_future_time_is_held(ews: Fixture) -> None:
    factory, client = ews
    c = make_client(client)
    due = in_hours(5)
    message = await create(c, "SendAndSaveCopy", "Deferred", due)
    assert code_of(message) == "NoError"
    assert folder_subjects(factory, SpecialFolder.OUTBOX) == ["Deferred"]
    assert folder_subjects(factory, SpecialFolder.SENT) == []
    assert folder_subjects(factory, SpecialFolder.DRAFTS) == []
    (row,) = rows(factory)
    assert row.state == "scheduled" and row.envelope_to == "[]"
    assert row.next_attempt_at is not None and row.next_attempt_at.astimezone(UTC) == due
    # nothing is delivered before its time
    assert folder_subjects_of(factory, "carol@example.com", SpecialFolder.INBOX) == []
    # and at its time it goes out, once, with the Sent copy
    assert release(factory, row.id, due + timedelta(seconds=10)) == "sent"
    assert folder_subjects_of(factory, "carol@example.com", SpecialFolder.INBOX) == ["Deferred"]
    assert folder_subjects(factory, SpecialFolder.SENT) == ["Deferred"]
    assert folder_subjects(factory, SpecialFolder.OUTBOX) == []


async def test_create_item_send_only_keeps_no_copy_when_it_goes(ews: Fixture) -> None:
    factory, client = ews
    c = make_client(client)
    due = in_hours(1)
    assert code_of(await create(c, "SendOnly", "No copy", due)) == "NoError"
    (row,) = rows(factory)
    assert release(factory, row.id, due + timedelta(seconds=10)) == "sent"
    assert folder_subjects_of(factory, "carol@example.com", SpecialFolder.INBOX) == ["No copy"]
    assert folder_subjects(factory, SpecialFolder.SENT) == []


async def test_what_a_program_wrote_goes_as_it_is_when_its_time_comes(ews: Fixture) -> None:
    """Also with a line that no mail server has to take. (What was held in webmail is composed anew
    then: nobody is there any more to hear of a refusal.)"""
    factory, client = ews
    due = in_hours(5)
    parts = ["Content-Type: text/plain\r\n\r\nA chair"]
    parts.append("Content-Type: text/html\r\n\r\n<p>" + "A chair, and a table. " * 60 + "</p>")
    body = "".join(f"--B\r\n{part}\r\n" for part in parts) + "--B--\r\n"
    raw = (
        f"From: {OWNER}\r\nTo: shop@example.net\r\nSubject: Offer\r\nMIME-Version: 1.0\r\n"
        f"Content-Type: multipart/alternative; boundary=B\r\n\r\n{body}"
    )
    await make_client(client).call(
        '<m:CreateItem MessageDisposition="SendOnly"><m:Items><t:Message>'
        f"<t:MimeContent>{base64.b64encode(raw.encode()).decode()}</t:MimeContent>"
        f"{deferred_property(due)}</t:Message></m:Items></m:CreateItem>"
    )
    (held,) = rows(factory)
    assert release(factory, held.id, due) == "sent"
    with session_scope(factory) as session:
        on_its_way = OutboundMessage.state == OutboundState.QUEUED
        (sent,) = session.scalars(select(OutboundMessage).where(on_its_way))
        assert bytes(sent.mime_blob or b"").partition(b"\r\n\r\n")[2] == body.encode()


async def test_create_item_a_time_in_the_past_sends_at_once(ews: Fixture) -> None:
    factory, client = ews
    c = make_client(client)
    assert code_of(await create(c, "SendAndSaveCopy", "Now", in_hours(-1))) == "NoError"
    assert folder_subjects(factory, SpecialFolder.SENT) == ["Now"]
    assert folder_subjects_of(factory, "carol@example.com", SpecialFolder.INBOX) == ["Now"]
    assert [r.state for r in rows(factory)] == ["sent"]


async def test_create_item_a_time_beyond_a_year_is_refused(ews: Fixture) -> None:
    factory, client = ews
    c = make_client(client)
    message = await create(c, "SendAndSaveCopy", "Far", in_hours(24 * 400))
    assert code_of(message) == "ErrorInvalidRequest"
    assert folder_subjects(factory, SpecialFolder.OUTBOX) == []
    assert rows(factory) == []


async def test_create_item_a_save_only_with_a_time_is_only_saved(ews: Fixture) -> None:
    factory, client = ews
    c = make_client(client)
    assert code_of(await create(c, "SaveOnly", "Draft", in_hours(5), "drafts")) == "NoError"
    assert folder_subjects(factory, SpecialFolder.DRAFTS) == ["Draft"]
    assert rows(factory) == []


@pytest.mark.parametrize("how", ["SendItem", "SendOnly", "SendAndSaveCopy"])
async def test_a_draft_for_somebody_without_an_address_is_not_held(ews: Fixture, how: str) -> None:
    """It would go to the others at its time, and what was typed for him into the queue."""
    factory, client = ews
    c = make_client(client)
    (created,) = await c.create_item(
        "SaveOnly", mime=draft_for("carol@example.com, Ben Moor"), saved_folder="drafts"
    )
    draft_id = item_id_of(created)
    field = '<t:ExtendedFieldURI PropertyTag="0x3FEF" PropertyType="SystemTime"/>'
    later = (
        f"<t:SetItemField>{field}<t:Message>{deferred_property(in_hours(5))}</t:Message>"
        "</t:SetItemField>"
    )
    if how == "SendItem":
        assert code_of(await update(c, draft_id, later)) == "NoError"
        (answer,) = await c.send_item(draft_id)
    else:
        answer = await update(c, draft_id, later, disposition=how)
    assert code_of(answer) == "ErrorInvalidRecipients"
    assert rows(factory) == [] and folder_subjects(factory, SpecialFolder.OUTBOX) == []
    assert folder_subjects(factory, SpecialFolder.DRAFTS) == ["Original subject"]


async def test_create_item_the_clients_retry_holds_one_message_not_two(ews: Fixture) -> None:
    """Mac Mail keeps a message in its Outbox until it is answered and sends the same MimeContent
    again: it carries its Message-ID, so it is held once. (A structured ``t:Message`` has none, as
    for an immediate send: ``smtp/sendkey.py``.)"""
    factory, client = ews
    c = make_client(client)
    mime = base64.b64encode(draft_mime(subject="Once", to="carol@example.com")).decode("ascii")
    request = (
        '<m:CreateItem MessageDisposition="SendAndSaveCopy"><m:Items><t:Message>'
        f"<t:MimeContent>{mime}</t:MimeContent>{deferred_property(in_hours(5))}"
        "</t:Message></m:Items></m:CreateItem>"
    )
    for _ in range(2):
        response = await c.call(request)
        code = response.find(f".//{{{NS_M}}}ResponseCode")
        assert code is not None and code.text == "NoError"
    assert len(rows(factory)) == 1
    assert folder_subjects(factory, SpecialFolder.OUTBOX) == ["Once"]


async def test_a_retry_finds_the_message_an_earlier_version_held(ews: Fixture) -> None:
    """The first request was answered into the void and the server updated before the second. A
    version up to 0.1.7 had stored the Message-ID cut at its second ``@``."""
    factory, client = ews
    c = make_client(client)
    raw = draft_mime(subject="Once", to="carol@example.com")
    raw = raw.replace(b"<draft-1@example.com>", b"<1$2$@jones@example.com>")
    mime = base64.b64encode(raw).decode("ascii")
    request = (
        '<m:CreateItem MessageDisposition="SendAndSaveCopy"><m:Items><t:Message>'
        f"<t:MimeContent>{mime}</t:MimeContent>{deferred_property(in_hours(5))}"
        "</t:Message></m:Items></m:CreateItem>"
    )
    await c.call(request)
    with session_scope(factory) as session:
        (held,) = session.scalars(select(Item).where(Item.internet_message_id.is_not(None)))
        assert held.internet_message_id == "<1$2$@jones@example.com>"
        held.internet_message_id = "<1$2$@jones>"
    await c.call(request)
    assert folder_subjects(factory, SpecialFolder.OUTBOX) == ["Once"]
    assert len(rows(factory)) == 1


# --------------------------------------------------------------------------- #
# SendItem and UpdateItem
# --------------------------------------------------------------------------- #


async def draft_with_time(c, moment: datetime | None, subject: str = "Held") -> str:  # noqa: ANN001
    message = await create(c, "SaveOnly", subject, moment, "drafts")
    assert code_of(message) == "NoError"
    return item_id_of(message)


async def test_send_item_holds_a_draft_with_a_future_time(ews: Fixture) -> None:
    factory, client = ews
    c = make_client(client)
    due = in_hours(2)
    item_id = await draft_with_time(c, due)
    (sent,) = await c.send_item(item_id, save_to_sent=True)
    assert code_of(sent) == "NoError"
    assert folder_subjects(factory, SpecialFolder.OUTBOX) == ["Held"]
    assert folder_subjects(factory, SpecialFolder.DRAFTS) == []
    assert folder_subjects(factory, SpecialFolder.SENT) == []
    assert envelopes(factory) == [[]], "only the scheduled row exists: nothing was queued to relay"
    (row,) = rows(factory)
    assert release(factory, row.id, due + timedelta(seconds=10)) == "sent"
    assert folder_subjects(factory, SpecialFolder.SENT) == ["Held"]


async def test_send_item_without_the_copy_keeps_none_when_it_goes(ews: Fixture) -> None:
    factory, client = ews
    c = make_client(client)
    due = in_hours(2)
    item_id = await draft_with_time(c, due)
    (sent,) = await c.send_item(item_id, save_to_sent=False)
    assert code_of(sent) == "NoError"
    (row,) = rows(factory)
    assert release(factory, row.id, due + timedelta(seconds=10)) == "sent"
    assert folder_subjects(factory, SpecialFolder.SENT) == []
    assert folder_subjects_of(factory, "carol@example.com", SpecialFolder.INBOX) == ["Held"]


async def test_send_item_again_with_a_later_time_changes_the_time_not_the_count(
    ews: Fixture,
) -> None:
    factory, client = ews
    c = make_client(client)
    item_id = await draft_with_time(c, in_hours(2))
    await c.send_item(item_id)
    (held,) = rows(factory)
    later = in_hours(9)
    changed = await update(c, item_id, set_property(later), disposition="SendOnly")
    assert code_of(changed) == "NoError"
    (again,) = rows(factory)
    assert again.id == held.id and again.next_attempt_at is not None
    assert again.next_attempt_at.astimezone(UTC) == later


def set_property(moment: datetime) -> str:
    return (
        "<t:SetItemField>"
        '<t:ExtendedFieldURI PropertyTag="0x3FEF" PropertyType="SystemTime"/>'
        f"<t:Message>{deferred_property(moment)}</t:Message></t:SetItemField>"
    )


async def test_update_item_send_only_holds_a_draft_that_got_a_time(ews: Fixture) -> None:
    factory, client = ews
    c = make_client(client)
    item_id = await draft_with_time(c, None, "Edited to wait")
    due = in_hours(3)
    message = await update(c, item_id, set_property(due), disposition="SendOnly")
    assert code_of(message) == "NoError", message
    assert folder_subjects(factory, SpecialFolder.OUTBOX) == ["Edited to wait"]
    assert folder_subjects_of(factory, "carol@example.com", SpecialFolder.INBOX) == []
    (row,) = rows(factory)
    assert row.state == "scheduled" and row.next_attempt_at is not None
    assert row.next_attempt_at.astimezone(UTC) == due


async def test_send_item_clearing_the_time_sends_it_now_and_drops_the_hold(ews: Fixture) -> None:
    factory, client = ews
    c = make_client(client)
    item_id = await draft_with_time(c, in_hours(3))
    await c.send_item(item_id)
    (held,) = rows(factory)
    cleared = await update(
        c,
        item_id,
        '<t:DeleteItemField><t:ExtendedFieldURI PropertyTag="0x3FEF" PropertyType="SystemTime"/>'
        "</t:DeleteItemField>",
        disposition="SendOnly",
    )
    assert code_of(cleared) == "NoError", cleared
    assert folder_subjects_of(factory, "carol@example.com", SpecialFolder.INBOX) == ["Held"]
    assert folder_subjects(factory, SpecialFolder.OUTBOX) == []
    assert [r.id for r in rows(factory) if r.state == "scheduled"] == []
    assert held.id not in [r.id for r in rows(factory) if r.state == "scheduled"]


async def test_send_item_with_a_time_beyond_a_year_is_refused(ews: Fixture) -> None:
    factory, client = ews
    c = make_client(client)
    item_id = await draft_with_time(c, in_hours(24 * 400))
    (sent,) = await c.send_item(item_id)
    assert code_of(sent) == "ErrorInvalidRequest"
    assert folder_subjects(factory, SpecialFolder.DRAFTS) == ["Held"], "the draft stays a draft"
    assert rows(factory) == []


# --------------------------------------------------------------------------- #
# The reading of the property, and the delegate
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("tag", ["0x3FEF", "0x3fef", "0X3FEF", "16367"])
def test_the_tag_is_read_in_every_spelling(tag: str) -> None:
    from xml.etree.ElementTree import fromstring

    element = fromstring(
        f'<t:Message xmlns:t="{NS_T}">{deferred_property(datetime(2027, 1, 1, tzinfo=UTC), tag)}'
        "</t:Message>"
    )
    assert deferred_time_in_request(element) == datetime(2027, 1, 1, tzinfo=UTC)


NOT_A_TIME = (
    '<t:ExtendedFieldURI PropertyTag="{tag}" PropertyType="{kind}"/><t:Value>{value}</t:Value>'
)


@pytest.mark.parametrize(
    ("tag", "kind", "value"),
    [
        ("0x3FEE", "SystemTime", "2027-01-01T00:00:00Z"),
        ("0x3FEF", "String", "2027-01-01T00:00:00Z"),
        ("0x3FEF", "SystemTime", "soon"),
    ],
)
def test_other_properties_and_unreadable_values_are_no_time(
    tag: str, kind: str, value: str
) -> None:
    from xml.etree.ElementTree import fromstring

    inner = NOT_A_TIME.format(tag=tag, kind=kind, value=value)
    element = fromstring(
        f'<t:Message xmlns:t="{NS_T}"><t:ExtendedProperty>{inner}</t:ExtendedProperty></t:Message>'
    )
    assert deferred_time_in_request(element) is None


async def test_a_delegate_cannot_defer_a_send_from_another_mailbox(ews: Fixture) -> None:
    """T6: the item is in someone else's mailbox: the hold is refused, nothing is queued."""
    factory, client = ews
    c = make_client(client)
    item_id = await draft_with_time(c, in_hours(3), "Alice's draft")
    with session_scope(factory) as session:
        create_user(session, "mallory@example.com", "pw")
        mallory = session.scalar(
            select(Mailbox).where(Mailbox.owner.has(primary_address="mallory@example.com"))
        )
        item = session.scalar(select(Item).where(Item.subject == "Alice's draft"))
        assert mallory is not None and item is not None
        ctx = SimpleNamespace(session=session, mailbox=mallory, config=None)
        with pytest.raises(SendRefusedError) as refused:
            defer_instead(cast(Any, ctx), item, save_copy=True, saved_folder=None)
        assert refused.value.code == "ErrorSendAsDenied"
    assert [r.state for r in rows(factory)] == [] and item_id


def folder_subjects_of(
    factory: sessionmaker[Session], address: str, role: SpecialFolder
) -> list[str]:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner.has(primary_address=address)))
        assert mailbox is not None
        folder = folder_by_role(session, mailbox.id, role)
        assert folder is not None
        return [r.subject for r in session.scalars(select(Item).where(Item.folder_id == folder.id))]


def test_the_scheduled_spec_survives_a_round_trip_with_a_copy_folder() -> None:
    spec = ss.Spec(5, datetime(2027, 1, 1, tzinfo=UTC), 1, 100, copy=False, copy_fid=7)
    assert ss.Spec.loads(spec.dumps()) == spec
    plain = ss.Spec(5, datetime(2027, 1, 1, tzinfo=UTC), 1, 100)
    assert json.loads(plain.dumps())["scheduled"].keys() == {
        "item_id",
        "due",
        "by",
        "bytes",
        "tok",
        "dg",
    }


# --------------------------------------------------------------------------- #
# The security review of the held message (H1, M2, L3, L4)
# --------------------------------------------------------------------------- #


async def _held_with_a_grantee(ews: Fixture, due: datetime) -> tuple[Any, Any, str, EwsClient]:
    """Alice's message held in her Outbox, and Mallory, an Editor on that Outbox (no send-as)."""
    factory, client = ews
    c = make_client(client)
    item_id = await draft_with_time(c, due, "Alice original")
    (sent,) = await c.send_item(item_id, save_to_sent=True)
    assert code_of(sent) == "NoError"
    with session_scope(factory) as session:
        create_user(session, "mallory@example.com", "pw")
        create_user(session, "victim2@example.com", "pw")
        alice = session.scalar(select(Mailbox).where(Mailbox.owner.has(primary_address=OWNER)))
        assert alice is not None
        outbox = folder_by_role(session, alice.id, SpecialFolder.OUTBOX)
        assert outbox is not None
        set_folder_permission(session, outbox, "Editor", "mallory@example.com")
    m = EwsClient(client, username="mallory@example.com", password="pw")
    found = await m.call(
        '<m:FindItem Traversal="Shallow"><m:ItemShape><t:BaseShape>IdOnly</t:BaseShape>'
        '</m:ItemShape><m:ParentFolderIds><t:DistinguishedFolderId Id="outbox"><t:Mailbox>'
        f"<t:EmailAddress>{OWNER}</t:EmailAddress></t:Mailbox></t:DistinguishedFolderId>"
        "</m:ParentFolderIds></m:FindItem>"
    )
    ids = [n.get("Id") for n in found.iter(f"{{{NS_T}}}ItemId")]
    assert ids and ids[0] is not None
    return factory, c, ids[0], m


async def test_h1_a_folder_grantee_cannot_change_a_held_message(ews: Fixture) -> None:
    due = in_hours(2)
    factory, _c, theirs, m = await _held_with_a_grantee(ews, due)
    changed = await update(
        m,
        theirs,
        subject_field("Wire the money"),
        body_field("Please pay the attacker."),
        set_field(
            "message:ToRecipients",
            f"<t:ToRecipients>{mailboxes('victim2@example.com')}</t:ToRecipients>",
        ),
        disposition="SaveOnly",
    )
    assert code_of(changed) != "NoError"
    (row,) = rows(factory)
    release(factory, row.id, due + timedelta(seconds=10))
    assert folder_subjects_of(factory, "victim2@example.com", SpecialFolder.INBOX) == []
    assert folder_subjects_of(factory, "carol@example.com", SpecialFolder.INBOX) == [
        "Alice original"
    ]


async def test_h1_a_folder_grantee_cannot_delete_a_held_message(ews: Fixture) -> None:
    due = in_hours(2)
    factory, _c, theirs, m = await _held_with_a_grantee(ews, due)
    (deleted,) = await m.delete_item(theirs, delete_type="HardDelete")
    assert code_of(deleted) != "NoError"
    assert folder_subjects(factory, SpecialFolder.OUTBOX) == ["Alice original"]
    assert [r.state for r in rows(factory)] == ["scheduled"]


async def test_h1_the_owner_saving_a_held_message_holds_the_new_content(ews: Fixture) -> None:
    factory, client = ews
    c = make_client(client)
    due = in_hours(2)
    item_id = await draft_with_time(c, due, "First")
    (sent,) = await c.send_item(item_id, save_to_sent=True)
    assert code_of(sent) == "NoError"
    (held,) = rows(factory)
    (changed,) = [await update(c, item_id, subject_field("Second"), disposition="SaveOnly")]
    assert code_of(changed) == "NoError"
    (again,) = rows(factory)
    assert again.id == held.id and again.state == "scheduled"
    assert release(factory, held.id, due + timedelta(seconds=10)) == "sent"
    assert folder_subjects_of(factory, "carol@example.com", SpecialFolder.INBOX) == ["Second"]


def _owner(session: Session) -> Mailbox:
    user = user_by_address(session, OWNER)
    assert user is not None and user.mailbox is not None
    return user.mailbox


def _fill(factory: sessionmaker[Session], count: int, first: int) -> None:
    with session_scope(factory) as session:
        mailbox = _owner(session)
        inbox = folder_by_role(session, mailbox.id, SpecialFolder.INBOX)
        assert inbox is not None
        session.execute(
            insert(Item),
            [
                {
                    "mailbox_id": mailbox.id,
                    "folder_id": inbox.id,
                    "mid": first + n,
                    "message_class": "IPM.Note",
                    "added_to_folder_cn": 1,
                    "change_number": 1,
                    "subject": f"Topic {n}",
                    "size": 100,
                }
                for n in range(count)
            ],
        )


def _steps_of(factory: sessionmaker[Session]) -> int:
    """How much SQLite works (in fifties of its steps) to say what is held in the mailbox."""
    steps = 0

    def step() -> int:
        nonlocal steps
        steps += 1
        return 0

    with session_scope(factory) as session:
        mailbox = _owner(session)
        connection = session.connection().connection.driver_connection
        assert connection is not None
        connection.set_progress_handler(step, 50)
        try:
            ss._scheduled_rows(session, mailbox.id)
        finally:
            connection.set_progress_handler(None, 0)
    return steps


@pytest.mark.parametrize("held", [0, 1, 30])
async def test_whether_an_item_is_held_does_not_cost_more_in_a_big_mailbox(
    ews: Fixture, held: int
) -> None:
    """It is asked after every item an EWS program changes, inside the write transaction, and the
    server went through all items of the mailbox for it, also when nothing is ever sent later. A
    Mac that marked 500 messages read in a mailbox of 8,600 kept everybody else waiting for ten
    seconds; with 2,000 the others got errors."""
    factory, client = ews
    c = make_client(client)
    for n in range(held):
        assert code_of(await create(c, "SendOnly", f"Later {n}", in_hours(5))) == "NoError"
    _fill(factory, 100, 100_000)
    small = _steps_of(factory)
    _fill(factory, 5_000, 200_000)
    large = _steps_of(factory)
    assert large <= small + 2, f"{small} with 100 messages in the mailbox, {large} with 5,100"
    with session_scope(factory) as session:
        mailbox = _owner(session)
        assert len(ss._scheduled_rows(session, mailbox.id)) == held


async def test_l4_saving_a_new_time_moves_the_hold(ews: Fixture) -> None:
    factory, client = ews
    c = make_client(client)
    item_id = await draft_with_time(c, in_hours(2), "Retimed")
    (sent,) = await c.send_item(item_id, save_to_sent=True)
    assert code_of(sent) == "NoError"
    later = in_hours(9)
    assert (
        code_of(await update(c, item_id, set_property(later), disposition="SaveOnly")) == "NoError"
    )
    (row,) = rows(factory)
    assert row.next_attempt_at is not None and row.next_attempt_at.astimezone(UTC) == later


async def test_l4_clearing_the_time_ends_the_hold(ews: Fixture) -> None:
    factory, client = ews
    c = make_client(client)
    item_id = await draft_with_time(c, in_hours(2), "Cleared")
    (sent,) = await c.send_item(item_id, save_to_sent=True)
    assert code_of(sent) == "NoError"
    clear = (
        '<t:DeleteItemField><t:ExtendedFieldURI PropertyTag="0x3FEF" PropertyType="SystemTime"/>'
        "</t:DeleteItemField>"
    )
    assert code_of(await update(c, item_id, clear, disposition="SaveOnly")) == "NoError"
    assert rows(factory) == []
    assert folder_subjects(factory, SpecialFolder.DRAFTS) == ["Cleared"]
    assert folder_subjects(factory, SpecialFolder.OUTBOX) == []


async def test_l4_a_deferred_time_of_another_type_is_not_accepted(ews: Fixture) -> None:
    factory, client = ews
    c = make_client(client)
    item_id = await draft_with_time(c, None, "Typed")
    text = (
        "<t:SetItemField>"
        '<t:ExtendedFieldURI PropertyTag="0x3FEF" PropertyType="String"/>'
        f'<t:Message><t:ExtendedProperty><t:ExtendedFieldURI PropertyTag="0x3FEF" '
        f'PropertyType="String"/><t:Value>{stamp(in_hours(3))}</t:Value></t:ExtendedProperty>'
        "</t:Message></t:SetItemField>"
    )
    assert code_of(await update(c, item_id, text, disposition="SendOnly")) != "NoError"
    assert rows(factory) == []


async def test_m2_deleting_a_held_message_over_ews_cancels_it(ews: Fixture) -> None:
    factory, client = ews
    c = make_client(client)
    item_id = await draft_with_time(c, in_hours(2), "Withdrawn")
    (sent,) = await c.send_item(item_id, save_to_sent=True)
    assert code_of(sent) == "NoError"
    (deleted,) = await c.delete_item(item_id, delete_type="MoveToDeletedItems")
    assert code_of(deleted) == "NoError"
    assert rows(factory) == []


async def test_l3_a_saved_folder_of_another_mailbox_is_not_held_for(ews: Fixture) -> None:
    factory, client = ews
    c = make_client(client)
    item_id = await draft_with_time(c, in_hours(2), "Elsewhere")
    with session_scope(factory) as session:
        create_user(session, "mallory@example.com", "pw")
        other = session.scalar(
            select(Mailbox).where(Mailbox.owner.has(primary_address="mallory@example.com"))
        )
        mine = session.scalar(select(Mailbox).where(Mailbox.owner.has(primary_address=OWNER)))
        item = session.scalar(select(Item).where(Item.subject == "Elsewhere"))
        assert other is not None and mine is not None and item is not None
        foreign = folder_by_role(session, other.id, SpecialFolder.SENT)
        ctx = SimpleNamespace(session=session, mailbox=mine, config=None)
        with pytest.raises(SendRefusedError):
            defer_instead(cast(Any, ctx), item, save_copy=True, saved_folder=foreign)
    assert rows(factory) == [] and item_id
