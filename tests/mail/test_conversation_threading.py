"""Delivery-time ConversationId/ConversationIndex synthesis.

With the delivery-time writer gone, every stored-value/inheritance assertion here goes red.
Threading is proven at the wire level — a reply chain (including the Sent copy)
shares ONE ConversationId over EAS, and replies to PRE-fix mail regroup.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from pyexchangeserver.content.conversation import (
    conversation_guid,
    conversation_id_hex,
    root_index,
)
from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.dataclasses.email import _conversation_id_value
from pyexchangeserver.smtp.submission import submit
from pyexchangeserver.store import (
    Item,
    Mailbox,
    SpecialFolder,
    create_item,
    create_user,
    delete_item,
)
from pyexchangeserver.store.service import folder_by_role
from raw_fields import MICROSOFT_365_ID, OUTLOOK_ID

FIXED = datetime(2026, 7, 17, 12, 0, tzinfo=UTC)


def _mailbox(session, address: str) -> Mailbox:
    user = create_user(session, address, "pw", display_name=address)
    box = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
    assert box is not None
    return box


def _mail(
    msg_id: str | None,
    *,
    in_reply_to: str | None = None,
    references: str | None = None,
    to: str = "alice@example.com",
    frm: str = "ext@example.net",
) -> bytes:
    lines = [f"From: {frm}", f"To: {to}", "Subject: s"]
    if msg_id is not None:
        lines.append(f"Message-ID: {msg_id}")
    if in_reply_to is not None:
        lines.append(f"In-Reply-To: {in_reply_to}")
    if references is not None:
        lines.append(f"References: {references}")
    return ("\r\n".join(lines) + "\r\n\r\nbody\r\n").encode("utf-8")


def _deliver(session, box: Mailbox, raw: bytes, *, role=SpecialFolder.INBOX) -> Item:
    return deliver(session, box, raw, folder_role=role, received_at=FIXED)


def _index(item: Item) -> bytes:
    assert item.conversation_index is not None
    return item.conversation_index


def test_root_mail_mints_deterministic_id_and_22_byte_index(session) -> None:
    box = _mailbox(session, "alice@example.com")
    item = _deliver(session, box, _mail("<root@x>"))
    guid = conversation_guid("<root@x>")
    assert item.conversation_id == conversation_id_hex(guid)
    assert _index(item) == root_index(guid, FIXED)
    assert len(_index(item)) == 22


def test_reply_via_in_reply_to_inherits_id_and_appends_child(session) -> None:
    box = _mailbox(session, "alice@example.com")
    root = _deliver(session, box, _mail("<root@x>"))
    reply = _deliver(session, box, _mail("<r1@x>", in_reply_to="<root@x>", references="<root@x>"))
    assert reply.conversation_id == root.conversation_id
    assert len(_index(reply)) == len(_index(root)) + 5
    assert _index(reply)[: len(_index(root))] == _index(root)


def test_second_level_reply_via_references_only(session) -> None:
    box = _mailbox(session, "alice@example.com")
    root = _deliver(session, box, _mail("<root@x>"))
    reply1 = _deliver(session, box, _mail("<r1@x>", in_reply_to="<root@x>", references="<root@x>"))
    # No In-Reply-To; References names root then r1 (oldest-first).
    reply2 = _deliver(session, box, _mail("<r2@x>", references="<root@x> <r1@x>"))
    assert reply2.conversation_id == root.conversation_id
    # r1 is root+5 (27 bytes); r2 is r1+5 = root+10 (32) and prefixes r1's index.
    assert len(_index(reply2)) == len(_index(root)) + 10
    assert _index(reply2)[: len(_index(reply1))] == _index(reply1)


def test_reply_regroups_with_prefix_parent(session) -> None:
    box = _mailbox(session, "alice@example.com")
    inbox = folder_by_role(session, box.id, SpecialFolder.INBOX)
    assert inbox is not None
    # A PRE-fix parent: NULL conversation columns, as every historical row carries.
    parent = create_item(
        session,
        folder=inbox,
        subject="p",
        internet_message_id="<old@x>",
        date_received=FIXED,
    )
    assert parent.conversation_id is None and parent.conversation_index is None
    reply = _deliver(session, box, _mail("<r@x>", in_reply_to="<old@x>"))
    # The reply inherits the very id the parent serializes to devices (protocol
    # -level equality against the EAS serializer helper).
    assert reply.conversation_id == _conversation_id_value(parent)


def test_parent_in_sent_folder_matches(session) -> None:
    box = _mailbox(session, "alice@example.com")
    # External-reply shape: the original lives in the owner's Sent folder.
    original = _deliver(session, box, _mail("<sent@x>"), role=SpecialFolder.SENT)
    reply = _deliver(session, box, _mail("<r@x>", in_reply_to="<sent@x>"))
    assert reply.conversation_id == original.conversation_id


def test_deleted_direct_parent_threads_via_ancestor(session) -> None:
    box = _mailbox(session, "alice@example.com")
    root = _deliver(session, box, _mail("<root@x>"))
    reply1 = _deliver(session, box, _mail("<r1@x>", in_reply_to="<root@x>", references="<root@x>"))
    delete_item(session, reply1)  # the direct parent of reply2 is gone
    reply2 = _deliver(
        session, box, _mail("<r2@x>", in_reply_to="<r1@x>", references="<root@x> <r1@x>")
    )
    assert reply2.conversation_id == root.conversation_id


def test_fresh_install_shape_orphans_converge(session) -> None:
    box = _mailbox(session, "alice@example.com")
    # Both reference a never-stored root (tier 2 mint from the root token).
    reply1 = _deliver(session, box, _mail("<r1@x>", references="<never@x>"))
    reply2 = _deliver(session, box, _mail("<r2@x>", references="<never@x> <r1@x>"))
    assert reply1.conversation_id == reply2.conversation_id
    assert reply1.conversation_id == conversation_id_hex(conversation_guid("<never@x>"))


def test_deleted_parent_siblings_converge(session) -> None:
    box = _mailbox(session, "alice@example.com")
    parent = _deliver(session, box, _mail("<p@x>"))
    reply2 = _deliver(session, box, _mail("<r2@x>", in_reply_to="<p@x>", references="<p@x>"))
    assert reply2.conversation_id == parent.conversation_id
    delete_item(session, parent)  # only the parent is deleted
    reply3 = _deliver(session, box, _mail("<r3@x>", in_reply_to="<p@x>", references="<p@x>"))
    # reply3 falls to tier 2 (root token <p@x>) and lands on reply2's id.
    assert reply3.conversation_id == reply2.conversation_id


@pytest.mark.parametrize(
    ("field", "ident"),
    [
        pytest.param("<p@x> ", "<p@x>", id="a blank behind"),
        pytest.param("<p@x> (added by postmaster@x)", "<p@x>", id="a comment behind"),
        pytest.param("\r\n <p@x>\t", "<p@x>", id="folded, a tab behind"),
        pytest.param(OUTLOOK_ID, OUTLOOK_ID, id="desktop Outlook, two at signs"),
    ],
)
def test_an_answer_finds_a_message_however_its_id_is_written(session, field, ident) -> None:
    """The id was stored with the blank or the comment behind it, or without its end, and whoever
    answered named the id itself: the message stood in a conversation of its own."""
    box = _mailbox(session, "alice@example.com")
    parent = _deliver(session, box, _mail(field))
    assert parent.internet_message_id == ident
    answer = _deliver(session, box, _mail("<r1@x>", in_reply_to=ident, references=ident))
    mine = _deliver(session, box, _mail("<r2@x>", in_reply_to=field), role=SpecialFolder.SENT)
    assert answer.conversation_id == mine.conversation_id == parent.conversation_id
    assert _index(answer)[: len(_index(parent))] == _index(parent)
    # ... and it is the conversation of the answers that arrive where the message is not
    other = _mailbox(session, "bob@example.com")
    orphan = _deliver(session, other, _mail("<r3@x>", references=ident))
    assert orphan.conversation_id == parent.conversation_id


def test_an_answer_that_quotes_an_encoded_id_finds_the_message(session) -> None:
    """Versions up to 0.1.7 sent long ids as encoded words, and the answers to those mails quote
    them as they were."""
    box = _mailbox(session, "alice@example.com")
    parent = _deliver(session, box, _mail(MICROSOFT_365_ID))
    encoded = (
        "=?utf-8?q?=3CDB9PR08MB6732C1D2E3F405162738495A6B7C2=40DB9PR08MB6?=\r\n"
        " =?utf-8?q?732=2Eeurprd08=2Eprod=2Eoutlook=2Eexample=3E?= <web.1@example.com>"
    )
    answer = _deliver(session, box, _mail("<r@x>", references=encoded))
    assert answer.conversation_id == parent.conversation_id


def test_trailing_whitespace_message_id_is_accepted_miss(session) -> None:
    box = _mailbox(session, "alice@example.com")
    inbox = folder_by_role(session, box.id, SpecialFolder.INBOX)
    assert inbox is not None
    # A row of a version up to 0.1.7 keeps the trailing space of the header (delivery stores the
    # id without it now), so the strict <p@x> token misses.
    parent = create_item(
        session,
        folder=inbox,
        subject="p",
        internet_message_id="<p@x> ",
        conversation_id="ABCDEF",
        date_received=FIXED,
    )
    reply = _deliver(session, box, _mail("<r@x>", in_reply_to="<p@x>"))
    assert reply.conversation_id != parent.conversation_id  # mints, does not inherit


def test_no_message_id_leaves_null_columns(session) -> None:
    box = _mailbox(session, "alice@example.com")
    item = _deliver(session, box, _mail(None))
    assert item.conversation_id is None
    assert item.conversation_index is None


def test_no_message_id_still_serializes_both_eas_elements(session) -> None:
    from pyexchangeserver.eas.dataclasses.email import serialize_email

    box = _mailbox(session, "alice@example.com")
    item = _deliver(session, box, _mail(None))
    app = serialize_email(item, [])
    assert app.find("ConversationId") is not None  # synthesized from mid, existing fallback
    assert app.find("ConversationIndex") is not None


def test_field_pass_sent_inbox_and_reply_share_one_id(session) -> None:
    alice = _mailbox(session, "alice@example.com")
    _mailbox(session, "bob@example.com")
    # Alice sends to Bob and saves to Sent.
    submit(session, alice, _mail("<orig@x>", to="bob@example.com", frm="alice@example.com"))
    # Fetch the two delivered copies by their message id.
    copies = session.scalars(select(Item).where(Item.internet_message_id == "<orig@x>")).all()
    assert len(copies) == 2  # Bob's Inbox copy + Alice's Sent copy
    ids = {c.conversation_id for c in copies}
    assert len(ids) == 1 and None not in ids
    # A reply back into Alice's mailbox inherits the same id (parent = Sent copy).
    reply = _deliver(session, alice, _mail("<reply@x>", in_reply_to="<orig@x>"))
    assert reply.conversation_id == next(iter(ids))


def test_pinned_received_gives_deterministic_index(session) -> None:
    box = _mailbox(session, "alice@example.com")
    _deliver(session, box, _mail("<p@x>"))
    a = deliver(session, box, _mail("<r@x>", in_reply_to="<p@x>"), received_at=FIXED)
    index_a = a.conversation_index
    b = deliver(session, box, _mail("<r@x>", in_reply_to="<p@x>"), received_at=FIXED)
    assert b.conversation_index == index_a  # determinism (same inputs incl. timestamp)
