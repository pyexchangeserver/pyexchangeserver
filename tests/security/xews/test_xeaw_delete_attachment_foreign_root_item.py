"""DeleteAttachment's error answer reads another account's item.

Attacker: ``mallory@example.com``, a signed-in account with credentials for her own mailbox only.
The EWS ids are unsigned (``ews/oxwsitemid.py``: fixed XOR masks over the mailbox id, the mid and
the attachment ordinal), so she can mint an AttachmentId whose embedded mailbox is the victim's.
``attachment_for_id`` refuses it -- nothing is deleted -- but the refusal must still carry the
schema-required ``m:RootItemId``, and ``_error_root_item_id`` builds it by looking the item up in
the DECODED mailbox (the victim's), answering that item's real ChangeKey (``CK<change number>``, a
per-mailbox counter) when it exists and ``CK0`` when it does not.

Secure behaviour: the answer for an id that decodes to ANOTHER account's item is exactly the answer
for an item that does not exist -- no ChangeKey of the victim's item, no difference between a live
item and a missing one -- and the victim's attachment and item stay untouched. What must keep
working is the caller's OWN mailbox: a valid own item id whose attachment is gone (the MS-OXWSATT
S01_TC13 flow) or never existed still answers with the item's real ChangeKey (the controls below).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from email.message import EmailMessage
from xml.etree.ElementTree import Element

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.delivery import deliver
from pyexchangeserver.ews.attachments import encode_attachment_id
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.folders import encode_change_key
from pyexchangeserver.ews.items import encode_item_id
from pyexchangeserver.ews.soap import NS_M
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    Attachment,
    Item,
    Mailbox,
    create_user,
    session_scope,
    touch_item,
)

MALLORY = "mallory@example.com"  # the attacker
VICTIM = "victim@example.com"


@dataclass(frozen=True, slots=True)
class Stored:
    """A delivered message with one attachment, as the store identifies it."""

    mailbox_id: int
    mid: int
    attach_number: int


@dataclass(slots=True)
class World:
    factory: sessionmaker[Session]
    http: TestClient
    mallory_item: Stored
    victim_item: Stored

    def client(self, address: str) -> EwsClient:
        return EwsClient(self.http, username=address, password="pw")

    def item(self, stored: Stored) -> tuple[int, int] | None:
        """The (change number, attachment count) the store holds for ``stored`` now, or None."""
        with session_scope(self.factory) as session:
            row = session.scalar(
                select(Item).where(Item.mailbox_id == stored.mailbox_id, Item.mid == stored.mid)
            )
            return None if row is None else (row.change_number, len(row.attachments))


def _message_with_attachment(subject: str) -> bytes:
    message = EmailMessage()
    message["From"] = "Sender <sender@remote.test>"
    message["To"] = "Someone <someone@example.com>"
    message["Subject"] = subject
    message["Message-ID"] = f"<{subject.lower()}@remote.test>"
    message.set_content("body")
    message.add_attachment(
        b"secret bytes", maintype="application", subtype="octet-stream", filename="notes.bin"
    )
    return message.as_bytes()


def _deliver_with_attachment(
    session: Session, address: str, subject: str, *, earlier_mail: int = 0, edits: int = 0
) -> Stored:
    """Deliver the message after ``earlier_mail`` plain ones (so its mid is higher) and touch it
    ``edits`` times (so its ChangeKey is higher): the two accounts' items must not share a mid or a
    ChangeKey, or a lookup in the wrong mailbox could not be told from one in the right one."""
    mailbox = session.scalar(select(Mailbox).where(Mailbox.owner.has(primary_address=address)))
    assert mailbox is not None
    for number in range(earlier_mail):
        filler = EmailMessage()
        filler["From"] = "Sender <sender@remote.test>"
        filler["Subject"] = f"Filler {number}"
        filler.set_content("filler")
        deliver(session, mailbox, filler.as_bytes())
    item = deliver(session, mailbox, _message_with_attachment(subject))
    session.flush()
    for _ in range(edits):
        touch_item(session, item)
    (attachment,) = item.attachments
    assert isinstance(attachment, Attachment)
    return Stored(mailbox.id, item.mid, attachment.attach_number)


@pytest_asyncio.fixture
async def world(factory: sessionmaker[Session]) -> AsyncIterator[World]:
    with session_scope(factory) as session:
        for address in (MALLORY, VICTIM):
            create_user(session, address, "pw", display_name=address.split("@")[0].title())
        mallory_item = _deliver_with_attachment(session, MALLORY, "Mallory")
        victim_item = _deliver_with_attachment(session, VICTIM, "Victim", earlier_mail=3, edits=4)
        assert victim_item.mid != mallory_item.mid
    http = TestClient(TestServer(build_ews_app(factory)))
    await http.start_server()
    try:
        yield World(factory, http, mallory_item, victim_item)
    finally:
        await http.close()


def _answer(message: Element) -> tuple[str, str, str]:
    """(ResponseClass, ResponseCode, RootItemChangeKey) of one DeleteAttachmentResponseMessage."""
    code = message.find(f"{{{NS_M}}}ResponseCode")
    root = message.find(f"{{{NS_M}}}RootItemId")
    assert code is not None and code.text is not None
    assert root is not None, "the answer must carry the schema-required m:RootItemId"
    return message.get("ResponseClass") or "", code.text, root.get("RootItemChangeKey") or ""


def _root_item_id(message: Element) -> str:
    root = message.find(f"{{{NS_M}}}RootItemId")
    assert root is not None
    return root.get("RootItemId") or ""


# --------------------------------------------------------------------------- #
# The finding: fails today
# --------------------------------------------------------------------------- #


async def test_xeaw_1_delete_attachment_error_does_not_reveal_a_foreign_item(world: World) -> None:
    """Mallory asks to delete three forged ids in the VICTIM's mailbox: their real attachment, a
    wrong attachment number on their real item, and an item that does not exist. Secure: all three
    answers are the same refusal with no ChangeKey of the victim's item, and nothing changed."""
    victim = world.victim_item
    forged = {
        "the victim's real attachment": encode_attachment_id(
            victim.mailbox_id, victim.mid, victim.attach_number
        ),
        "a wrong attachment number on the victim's real item": encode_attachment_id(
            victim.mailbox_id, victim.mid, 99
        ),
        "an item that does not exist in the victim's mailbox": encode_attachment_id(
            victim.mailbox_id, victim.mid + 1000, 0
        ),
    }
    before = world.item(victim)
    assert before is not None and before[1] == 1
    victim_key = encode_change_key(before[0])
    assert victim_key != "CK0"

    messages = await world.client(MALLORY).delete_attachment(*forged.values())
    answers = dict(zip(forged, (_answer(m) for m in messages), strict=True))

    # The refusal itself is right (this half holds today) and nothing was written.
    for what, (response_class, code, _key) in answers.items():
        assert (response_class, code) == ("Error", "ErrorInvalidAttachmentId"), what
    assert world.item(victim) == before, "the victim's item or attachment was touched"

    # The leak: the victim's item answers with its real ChangeKey, a missing one with CK0.
    problems: list[str] = []
    keys = {what: key for what, (_class, _code, key) in answers.items()}
    for what, key in keys.items():
        if key == victim_key:
            problems.append(f"for {what} the answer carries the victim's real ChangeKey {key!r}")
    if len(set(keys.values())) != 1:
        problems.append(
            "the answers differ, so existence and the change counter can be read off them: "
            + "; ".join(f"{what} -> {key!r}" for what, key in keys.items())
        )
    assert not problems, f"{MALLORY} read {VICTIM}'s mailbox: " + " | ".join(problems)


# --------------------------------------------------------------------------- #
# Controls: pass today, and must keep passing after the fix
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("variant", ["attachment already deleted", "no such attachment number"])
async def test_xeaw_1_control_a_valid_own_item_still_answers_with_its_real_change_key(
    world: World, variant: str
) -> None:
    """The shape MS-OXWSATT S01_TC13 relies on, in the caller's OWN mailbox: the refusal names the
    item the id hangs on (RootItemId) and carries its current ChangeKey, not a placeholder."""
    own = world.mallory_item
    client = world.client(MALLORY)
    own_id = encode_attachment_id(own.mailbox_id, own.mid, own.attach_number)
    if variant == "attachment already deleted":
        (deleted,) = await client.delete_attachment(own_id)
        assert _answer(deleted)[:2] == ("Success", "NoError")
        target = own_id
    else:
        target = encode_attachment_id(own.mailbox_id, own.mid, 99)

    (refused,) = await client.delete_attachment(target)

    current = world.item(own)
    assert current is not None
    response_class, code, key = _answer(refused)
    assert (response_class, code) == ("Error", "ErrorInvalidAttachmentId")
    assert key == encode_change_key(current[0])
    assert _root_item_id(refused) == encode_item_id(own.mailbox_id, own.mid)


async def test_xeaw_1_control_an_own_id_for_a_missing_item_answers_the_placeholder_key(
    world: World,
) -> None:
    """The reference shape for 'an item that does not exist': the refusal still carries both
    RootItemId attributes (schema-required), with the CK0 placeholder as its ChangeKey."""
    own = world.mallory_item
    (refused,) = await world.client(MALLORY).delete_attachment(
        encode_attachment_id(own.mailbox_id, own.mid + 1000, 0)
    )
    assert _answer(refused) == ("Error", "ErrorInvalidAttachmentId", "CK0")
    assert _root_item_id(refused) != ""
