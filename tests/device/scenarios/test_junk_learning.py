"""Mark a mail as Junk / Not Junk; the content spam filter learns from it.

Catalogue: Mail, "Mark as Junk / Not Junk" (``rspamd learning after H``). The user's own
classification is the training signal of the spam filter (here a fake rspamd; the real one is
rspamd): a message moved INTO Junk Email is taught to it as spam, one moved OUT
of Junk Email into the Inbox (or marked "not junk") as ham. Both devices speak their own dialect for
it -- the iPhone a MoveItems, the Mac a MoveItem or a MarkAsJunk -- and each of them is covered.
Whatever happens to the learning, the device's request is answered normally and at once.
"""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import select

from fake_rspamd import FakeRspamd
from pyexchangeserver.delivery import deliver
from pyexchangeserver.store import Item, Mailbox, SpecialFolder, session_scope, user_by_address
from scenarios.devices import World

PASSWORD = "controller-password"  # what the spam_world fixture's client authenticates with


def _stored_mime(world: World, subject: str) -> bytes:
    with session_scope(world.server.factory) as session:
        item = session.scalar(select(Item).where(Item.subject == subject))
        assert item is not None and item.mime_blob is not None
        return bytes(item.mime_blob)


def _drop_stored_mime(world: World, subject: str) -> None:
    with session_scope(world.server.factory) as session:
        item = session.scalar(select(Item).where(Item.subject == subject))
        assert item is not None
        item.mime_blob = None


def _file_in_junk(world: World, subject: str) -> None:
    """A message the server itself filed in Junk (a filter verdict), not one the user moved."""
    raw = (
        f"From: Carol Example <carol@remote.example>\r\nTo: {world.address}\r\n"
        f"Subject: {subject}\r\nDate: Tue, 21 Jul 2026 09:30:00 +0000\r\n\r\nBuy now.\r\n"
    ).encode()
    with session_scope(world.server.factory) as session:
        user = user_by_address(session, world.address)
        assert user is not None
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
        assert mailbox is not None
        deliver(session, mailbox, raw, folder_role=SpecialFolder.JUNK)


# --------------------------------------------------------------------------- #
# The iPhone: EAS MoveItems
# --------------------------------------------------------------------------- #


async def test_m10_iphone_moving_mail_into_junk_teaches_spam(
    spam_world: World, fake_rspamd: FakeRspamd
) -> None:
    world = spam_world
    await world.deliver_mail("Cheap pills", body="Buy now.")
    (mail,) = await world.iphone.sync("Inbox")

    await world.iphone.move(mail.server_id, "Inbox", "Junk Email")
    await world.server.rspamd_drain()

    (learned,) = fake_rspamd.learned_spam
    assert learned.body == _stored_mime(world, "Cheap pills")  # the message itself, verbatim
    assert learned.headers["Password"] == PASSWORD
    assert fake_rspamd.learned_ham == []
    assert fake_rspamd.checks == []  # a move is not a scoring request
    assert [i.subject for i in await world.mac.items("junkemail")] == ["Cheap pills"]


async def test_m10_iphone_moving_mail_out_of_junk_to_the_inbox_teaches_ham(
    spam_world: World, fake_rspamd: FakeRspamd
) -> None:
    world = spam_world
    _file_in_junk(world, "Quarterly report")
    (mail,) = await world.iphone.sync("Junk Email")

    await world.iphone.move(mail.server_id, "Junk Email", "Inbox")
    await world.server.rspamd_drain()

    (learned,) = fake_rspamd.learned_ham
    assert learned.body == _stored_mime(world, "Quarterly report")
    assert learned.headers["Password"] == PASSWORD
    assert fake_rspamd.learned_spam == []
    assert [i.subject for i in await world.mac.items("inbox")] == ["Quarterly report"]


async def test_m10_iphone_moves_that_say_nothing_about_junk_teach_nothing(
    spam_world: World, fake_rspamd: FakeRspamd
) -> None:
    world = spam_world
    await world.mac.create_folder("Archive")
    await world.iphone.refresh_folders()
    await world.deliver_mail("Keep this")
    _file_in_junk(world, "Junk to archive")
    (kept,) = await world.iphone.sync("Inbox")
    (junked,) = await world.iphone.sync("Junk Email")

    await world.iphone.move(kept.server_id, "Inbox", "Archive")  # not a classification
    await world.iphone.move(junked.server_id, "Junk Email", "Archive")  # out of Junk, but not Inbox
    await world.server.rspamd_drain()

    assert fake_rspamd.requests == []


async def test_m10_a_message_with_no_stored_mime_teaches_nothing(
    spam_world: World, fake_rspamd: FakeRspamd
) -> None:
    world = spam_world
    await world.deliver_mail("No mime")
    _drop_stored_mime(world, "No mime")
    (mail,) = await world.iphone.sync("Inbox")

    await world.iphone.move(mail.server_id, "Inbox", "Junk Email")  # still moves
    await world.server.rspamd_drain()

    assert fake_rspamd.requests == []
    assert [i.subject for i in await world.mac.items("junkemail")] == ["No mime"]


# --------------------------------------------------------------------------- #
# The Mac: EWS MoveItem and MarkAsJunk
# --------------------------------------------------------------------------- #


async def test_m10_mac_moving_mail_into_junk_and_back_teaches_spam_then_ham(
    spam_world: World, fake_rspamd: FakeRspamd
) -> None:
    world = spam_world
    await world.deliver_mail("Cheap pills")
    mime = _stored_mime(world, "Cheap pills")

    await world.mac.move(await world.mac.item("inbox", "Cheap pills"), "junkemail")
    await world.server.rspamd_drain()
    assert [r.body for r in fake_rspamd.learned_spam] == [mime]
    assert fake_rspamd.learned_ham == []

    await world.mac.move(await world.mac.item("junkemail", "Cheap pills"), "inbox")
    await world.server.rspamd_drain()
    assert [r.body for r in fake_rspamd.learned_ham] == [mime]
    assert len(fake_rspamd.learned_spam) == 1


async def test_m10_mac_mark_as_junk_teaches_spam_and_moves(
    spam_world: World, fake_rspamd: FakeRspamd
) -> None:
    world = spam_world
    await world.deliver_mail("Cheap pills")
    item = await world.mac.item("inbox", "Cheap pills")

    await world.mac.ews.mark_as_junk(item.item_id, is_junk=True, move=True)
    await world.server.rspamd_drain()

    assert [r.body for r in fake_rspamd.learned_spam] == [_stored_mime(world, "Cheap pills")]
    assert fake_rspamd.learned_ham == []
    assert [i.subject for i in await world.mac.items("junkemail")] == ["Cheap pills"]


async def test_m10_mac_mark_as_not_junk_teaches_ham_and_moves_back(
    spam_world: World, fake_rspamd: FakeRspamd
) -> None:
    world = spam_world
    _file_in_junk(world, "Quarterly report")
    item = await world.mac.item("junkemail", "Quarterly report")

    await world.mac.ews.mark_as_junk(item.item_id, is_junk=False, move=True)
    await world.server.rspamd_drain()

    assert [r.body for r in fake_rspamd.learned_ham] == [_stored_mime(world, "Quarterly report")]
    assert fake_rspamd.learned_spam == []
    assert [i.subject for i in await world.mac.items("inbox")] == ["Quarterly report"]


async def test_m10_mark_as_junk_without_a_move_still_teaches(
    spam_world: World, fake_rspamd: FakeRspamd
) -> None:
    """The classification is the signal, not the folder: MoveItem="false" leaves the mail where it
    is (as today) but the filter is still told what the user said it is."""
    world = spam_world
    await world.deliver_mail("Cheap pills")
    item = await world.mac.item("inbox", "Cheap pills")

    await world.mac.ews.mark_as_junk(item.item_id, is_junk=True, move=False)
    await world.server.rspamd_drain()

    assert len(fake_rspamd.learned_spam) == 1
    assert [i.subject for i in await world.mac.items("inbox")] == ["Cheap pills"]
    assert await world.mac.items("junkemail") == []


async def test_m10_mark_as_junk_of_an_unknown_item_teaches_nothing(
    spam_world: World, fake_rspamd: FakeRspamd
) -> None:
    world = spam_world
    await world.deliver_mail("Cheap pills")
    item = await world.mac.item("inbox", "Cheap pills")
    await world.mac.delete(item)  # permanently: its id is now unknown

    (message,) = await world.mac.ews.mark_as_junk(item.item_id, is_junk=True)
    await world.server.rspamd_drain()

    assert message.get("ResponseClass") == "Error"
    assert fake_rspamd.requests == []


# --------------------------------------------------------------------------- #
# Learning never gets in the client's way
# --------------------------------------------------------------------------- #


async def test_m10_the_answer_does_not_wait_for_the_learning(
    spam_world: World, fake_rspamd: FakeRspamd
) -> None:
    world = spam_world
    fake_rspamd.learn_gate = asyncio.Event()  # the controller takes the request and sits on it
    await world.deliver_mail("Cheap pills")
    (mail,) = await world.iphone.sync("Inbox")

    await asyncio.wait_for(world.iphone.move(mail.server_id, "Inbox", "Junk Email"), timeout=5)
    await asyncio.sleep(0.2)  # let the background request reach the (held) controller
    assert len(fake_rspamd.learned_spam) == 1

    fake_rspamd.learn_gate.set()
    await world.server.rspamd_drain()
    assert [i.subject for i in await world.mac.items("junkemail")] == ["Cheap pills"]


@pytest.mark.parametrize("failure", ["refused", "unreachable"])
async def test_m10_a_failing_controller_does_not_fail_the_move(
    spam_world: World, fake_rspamd: FakeRspamd, failure: str, caplog: pytest.LogCaptureFixture
) -> None:
    world = spam_world
    if failure == "refused":
        fake_rspamd.learn_status = 403  # wrong controller password
    else:
        await fake_rspamd.stop()  # nothing is listening any more
    await world.deliver_mail("Cheap pills")
    (mail,) = await world.iphone.sync("Inbox")

    await world.iphone.move(mail.server_id, "Inbox", "Junk Email")  # raises if Status != 3
    await world.server.rspamd_drain()

    assert [i.subject for i in await world.mac.items("junkemail")] == ["Cheap pills"]
    assert any("rspamd learn failed" in r.getMessage() for r in caplog.records)
    assert "controller-password" not in caplog.text


async def test_m10_unconfigured_builds_no_learning_at_all(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without rspamd the move handlers get no queue, so not even the stored MIME is read."""
    from pyexchangeserver.eas import transport as eas_transport
    from pyexchangeserver.ews import transport as ews_transport

    def forbidden(*_a: object, **_kw: object) -> None:
        raise AssertionError("a learning queue was built with rspamd unconfigured")

    monkeypatch.setattr(eas_transport, "LearnQueue", forbidden)
    monkeypatch.setattr(ews_transport, "LearnQueue", forbidden)
    await world.deliver_mail("Cheap pills")
    (mail,) = await world.iphone.sync("Inbox")

    await world.iphone.move(mail.server_id, "Inbox", "Junk Email")
    await world.mac.move(await world.mac.item("junkemail", "Cheap pills"), "inbox")
    await world.mac.ews.mark_as_junk((await world.mac.item("inbox", "Cheap pills")).item_id)

    assert [i.subject for i in await world.mac.items("junkemail")] == ["Cheap pills"]
