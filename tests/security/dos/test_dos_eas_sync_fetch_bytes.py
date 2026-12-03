"""One EAS Sync request may make the server serve any number of bytes by Fetch.

Attacker: any account with valid credentials for its OWN mailbox, holding one large message: the
SMTP listener takes messages of up to 32 MiB, and mailing oneself one is ordinary use. Sync's
``Commands > Fetch`` is how the iPhone opens a message (``MIMESupport`` 2 and a Type 4
``BodyPreference``; the 22 recorded ones carry one Fetch each and are answered with 288 to 789
bytes).

``eas/commands/sync.py`` ``_apply_client_commands`` caps the NUMBER of commands in a Sync
(``MAX_SYNC_COMMANDS`` = 200, [MS-ASCMD] 3.1.5.10, root Status 4 above it) but not what they add up
to. Each Fetch of an item builds its whole ``ApplicationData`` -- for a MIME body, the whole message
as text -- and keeps it in the response tree; nothing dedupes or totals the Fetches, so 200 Fetches
of one message are 200 copies, encoded to WBXML and sent only when the last is done, in one worker
thread. It is the defect ItemOperations had and no longer has, found there on the path the phone
really uses.

Measured on this code (one 256 KiB attachment in the Inbox, Sync Fetches of it as the phone sends
them: Type 4 MIME, ``GetChanges`` 0; server and test client share the process): 10 Fetches in a
168-byte request drew a 3.4 MiB answer, 25 drew 8.5 MiB, 100 drew 33.9 MiB, and 200 (the command
cap) drew 67.7 MiB in 3.5 s from a 1,688-byte request, taking the process from 144 to 370 MiB. The
cost is linear in Fetches x message size: 200 Fetches of the largest message a received mail can
be (a 24 MiB attachment, a 32 MiB MIME body) ask for 6.4 GB, three times the service's 2 GB cap (by
that ratio; not run).

Secure behaviour asserted: ONE Sync of 100 Fetches of one message is not answered with more than
the budget of message data, the first Fetch that serves anything aside (it is always answered
whole, so a lone big message is never refused for its size). The budget is ItemOperations' own,
``itemoperations.MAX_ANSWER_BYTES`` (48 MiB): one limit, counted the same way,
for both ways a client reads a message. The tests patch it to ``SMALL_BUDGET`` to keep their data
small, as the ItemOperations tests do.

The status of a Fetch past the budget is the fix's choice among the spec's. [MS-ASCMD] 2.2.3.177.17
has no "too large" for a Sync Fetch (ItemOperations' Status 11, "the requested data size is too
large", is not one of its values). Status 16, "Retry" ("Resend the request"), is the one that asks a
client to ask again; 8 ("Object not found") and 6 ("Stop sending the item. This is not a transient
condition") tell it the item is gone or broken, and 5 has it consider a full resync from SyncKey 0.
The tests pin 16.

The controls below pin the fix itself. A Sync whose Fetches fit the budget is answered byte for
byte as it is with no budget at all. Past it, the Fetch that would take the total over and every
one after it is Status 16 with its ServerId and no data; the Sync and the collection stay Status 1;
and asked for again alone the Fetch is served whole. The first Fetch that serves anything is served
whatever its size (a missing ServerId before it does not use it up), and one after the budget is
gone is still Status 8. A Sync that asks for the server's changes as well is held to the budget
too. The budget is one per request, shared by every collection in it. Changes and Adds in the same
request are applied and answered as ever, after a refusal too. A Fetch the budget has run out for
is not built (the work is bounded as well). A Fetch is counted exactly as ItemOperations counts the
same message. And 200 Fetches of an ordinary message all fit the real budget.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from email.message import EmailMessage
from pathlib import Path
from typing import Any, NamedTuple

import pytest
import pytest_asyncio
from sqlalchemy import select

from inprocess_server import Account, InProcessServer
from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.commands import itemoperations, sync
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.store import Folder, Item, Mailbox, SpecialFolder, move_item, session_scope
from pyexchangeserver.store.service import folder_by_role

ATTACKER = "mallory@example.com"
PASSWORD = "pw"

#: [MS-ASCMD] 2.2.3.177.17 Status 16, "Retry": what a Fetch past the budget is answered with.
RETRY = "16"
#: The budget the tests run under, in place of ``itemoperations.MAX_ANSWER_BYTES``: about a dozen
#: of the Fetches below (87 KiB of message text each) fit it.
SMALL_BUDGET = 1024 * 1024
#: The Fetches of the attack: half of what the command cap allows.
ATTACK_FETCHES = 100
#: The attachment of the message every test fetches: it makes a Type 4 body of 87 KiB, a hundred
#: times the biggest answer the recorded phone was given.
ATTACHMENT_BYTES = 64 * 1024


def _message(subject: str, attachment: int) -> bytes:
    message = EmailMessage()
    message["From"] = ATTACKER
    message["To"] = ATTACKER
    message["Subject"] = subject
    message["Message-ID"] = f"<dos11-{subject.replace(' ', '-')}@example.com>"
    message.set_content("see attached")
    message.add_attachment(
        bytes(range(256)) * (attachment // 256),
        maintype="application",
        subtype="octet-stream",
        filename="blob.bin",
    )
    return message.as_bytes()


def _deliver(server: InProcessServer, subject: str, attachment: int = ATTACHMENT_BYTES) -> str:
    """Deliver a message to the account's Inbox; its ServerId."""
    with session_scope(server.factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        return str(deliver(session, mailbox, _message(subject, attachment)).mid)


def _folder_id(server: InProcessServer, role: SpecialFolder) -> str:
    with session_scope(server.factory) as session:
        fid = session.scalar(select(Folder.fid).where(Folder.special_role == role.value))
        assert fid is not None
        return str(fid)


class Inbox(NamedTuple):
    server: InProcessServer
    fid: str  # the Inbox's CollectionId
    mid: str  # the ServerId of the message with the 64 KiB attachment
    other: str  # the ServerId of a second, small message


@pytest_asyncio.fixture
async def inbox(tmp_path: Path) -> AsyncIterator[Inbox]:
    """A server whose one account holds a message with a 64 KiB attachment and a small one."""
    async with InProcessServer(tmp_path, [Account(ATTACKER, PASSWORD)]) as server:
        big = _deliver(server, "the big one")
        small = _deliver(server, "the small one", 256)
        yield Inbox(server, _folder_id(server, SpecialFolder.INBOX), big, small)


def _child(element: Element, tag: str) -> Element:
    child = element.find(tag)
    assert child is not None, f"{element.tag} has no {tag}"
    return child


def _text(element: Element, tag: str) -> str | None:
    return _child(element, tag).text


def _key(collection: Element) -> str:
    key = _text(collection, "SyncKey")
    assert key
    return key


def _fetch(server_id: str) -> Element:
    fetch = Element("AirSync", "Fetch")
    fetch.add(Element("AirSync", "ServerId", text=server_id))
    return fetch


def _mark_read(server_id: str) -> Element:
    change = Element("AirSync", "Change")
    change.add(Element("AirSync", "ServerId", text=server_id))
    change.add(Element("AirSync", "ApplicationData")).add(Element("Email", "Read", text="1"))
    return change


def _add_contact(client_id: str) -> Element:
    add = Element("AirSync", "Add")
    add.add(Element("AirSync", "ClientId", text=client_id))
    add.add(Element("AirSync", "ApplicationData")).add(
        Element("Contacts", "FileAs", text="Carol Jones")
    )
    return add


def _blocks(response: Element) -> list[Element]:
    """The Collection blocks of a Sync answer, in order."""
    return [c for c in _child(response, "Collections").children if c.tag == "Collection"]


def _fetches(block: Element) -> list[Element]:
    """The Fetch answers of a Collection block, in the order the Fetches were sent."""
    responses = block.find("Responses")
    return [] if responses is None else [c for c in responses.children if c.tag == "Fetch"]


def _statuses(block: Element) -> list[str | None]:
    return [_text(fetch, "Status") for fetch in _fetches(block)]


def _data_bytes(element: Element) -> int:
    """The bytes of text (as UTF-8) and opaque data in the tree under ``element``: what the server
    counts a Fetch's data as."""
    total = 0
    pending = [element]
    while pending:
        node = pending.pop()
        pending.extend(node.children)
        total += len(node.text.encode("utf-8")) if node.text is not None else 0
        total += len(node.data) if node.data is not None else 0
    return total


def _served_bytes(fetches: Sequence[Element]) -> int:
    """The data the answered (Status 1) Fetches among ``fetches`` carry."""
    return sum(
        _data_bytes(_child(fetch, "ApplicationData"))
        for fetch in fetches
        if _text(fetch, "Status") == "1"
    )


def _flat(element: Element) -> list[tuple[str, str | None, bytes | None]]:
    """The tree in document order as ``(tag, text, data)``, every SyncKey's text blanked: each mint
    carries a nonce of its own ([MS-ASCMD] R5020), so two devices never read the same key."""
    flat = []
    pending = [element]
    while pending:
        node = pending.pop()
        flat.append((node.tag, None if node.tag == "SyncKey" else node.text, node.data))
        pending.extend(reversed(node.children))
    return flat


def _stored_mime(server: InProcessServer, mid: str) -> str:
    with session_scope(server.factory) as session:
        item = session.scalar(select(Item).where(Item.mid == int(mid)))
        assert item is not None
        blob = item.mime_blob
        assert blob is not None
        return blob.decode("utf-8")


def _body_data(fetch: Element) -> str | None:
    return _text(_child(_child(fetch, "ApplicationData"), "Body"), "Data")


class Phone:
    """A device of the account that has primed the folders it names and listed what they hold, as
    the recorded iPhone has by the time it opens a message; it keeps the SyncKey of each."""

    def __init__(self, server: InProcessServer, device_id: str = "phone") -> None:
        self.device = EasClient(
            server.http(), username=ATTACKER, password=PASSWORD, device_id=device_id
        )
        self.keys: dict[str, str] = {}

    async def prime(self, *fids: str) -> Phone:
        await self.device.folder_sync("0")
        for fid in fids:
            key = _key(await self.device.sync(fid, "0"))
            listed = await self.device.sync_poll(fid, key, body_type=1)
            self.keys[fid] = key if listed is None else _key(listed)
        return self

    async def sync(self, *blocks: tuple[str, Sequence[Element]], changes: bool = False) -> Element:
        """One Sync with a Collection per ``(CollectionId, commands)``, in order, shaped as the
        phone's Fetch Sync is: ``GetChanges`` 0 (1 with ``changes``), MIME for all messages, a
        Type 4 body. Returns the answer, which must not be a failure of the Sync as a whole; every
        collection's new SyncKey is kept for the next."""
        request = Element("AirSync", "Sync")
        collections = request.add(Element("AirSync", "Collections"))
        for fid, commands in blocks:
            collection = collections.add(Element("AirSync", "Collection"))
            collection.add(Element("AirSync", "SyncKey", text=self.keys[fid]))
            collection.add(Element("AirSync", "CollectionId", text=fid))
            collection.add(Element("AirSync", "GetChanges", text="1" if changes else "0"))
            options = collection.add(Element("AirSync", "Options"))
            options.add(Element("AirSync", "MIMESupport", text="2"))
            options.add(Element("AirSyncBase", "BodyPreference")).add(
                Element("AirSyncBase", "Type", text="4")
            )
            holder = collection.add(Element("AirSync", "Commands"))
            for command in commands:
                holder.add(command)
        response = await self.device.send("Sync", request)
        assert response is not None and response.find("Status") is None
        for block in _blocks(response):
            self.keys[_text(block, "CollectionId") or ""] = _key(block)
        return response

    async def fetch_bytes(self, fid: str, mid: str) -> int:
        """What one Fetch of ``mid`` is worth to the budget, read off an answer given with all of
        the real budget to spare."""
        block = _blocks(await self.sync((fid, [_fetch(mid)])))[0]
        assert _statuses(block) == ["1"]
        return _served_bytes(_fetches(block))


async def test_dos11_one_sync_request_does_not_serve_unbounded_message_bytes(
    inbox: Inbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """100 Fetches of one 87 KiB message (8.7 MiB asked for) under a 1 MiB budget: at most that
    much of it comes back."""
    phone = await Phone(inbox.server).prime(inbox.fid)

    # Control: one Fetch works and returns the message, so the failure below is the missing
    # budget and not the setup.
    one = await phone.fetch_bytes(inbox.fid, inbox.mid)
    assert one > ATTACHMENT_BYTES
    monkeypatch.setattr(itemoperations, "MAX_ANSWER_BYTES", SMALL_BUDGET)

    answer = await phone.sync((inbox.fid, [_fetch(inbox.mid) for _ in range(ATTACK_FETCHES)]))
    served = _served_bytes(_fetches(_blocks(answer)[0]))

    assert served <= SMALL_BUDGET, (
        f"one Sync of {ATTACK_FETCHES} Fetches of a {one / 1024:.0f} KiB message "
        f"({ATTACK_FETCHES * one / 1024 / 1024:.1f} MiB asked for) was answered with "
        f"{served / 1024 / 1024:.1f} MiB of message data under a budget of "
        f"{SMALL_BUDGET / 1024 / 1024:.0f} MiB; the request is ~1 KB, the answer is built in "
        "memory (several times its size at peak) and only the command count is capped"
    )


async def test_dos11_the_fetch_past_the_budget_and_all_after_it_are_status_16(
    inbox: Inbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under a budget of two and a half Fetches the third and all after it, even a Fetch of the
    small message, are Status 16 with their ServerId and nothing else. The Sync and the collection
    are Status 1 as for any Sync, and the refused Fetch asked for alone is served whole."""
    phone = await Phone(inbox.server).prime(inbox.fid)
    one = await phone.fetch_bytes(inbox.fid, inbox.mid)
    monkeypatch.setattr(itemoperations, "MAX_ANSWER_BYTES", one * 5 // 2)

    commands = [_fetch(mid) for mid in (inbox.mid, inbox.mid, inbox.mid, inbox.other, inbox.mid)]
    (block,) = _blocks(await phone.sync((inbox.fid, commands)))
    assert _text(block, "Status") == "1"
    fetches = _fetches(block)
    assert [_text(fetch, "Status") for fetch in fetches] == ["1", "1", RETRY, RETRY, RETRY]
    assert [_text(fetch, "ServerId") for fetch in fetches] == [
        inbox.mid,
        inbox.mid,
        inbox.mid,
        inbox.other,
        inbox.mid,
    ]
    for refused in fetches[2:]:
        assert [child.tag for child in refused.children] == ["ServerId", "Status"]

    # Asked for again in a Sync of its own, with the key the refusing Sync handed out.
    (block,) = _blocks(await phone.sync((inbox.fid, [_fetch(inbox.mid)])))
    (again,) = _fetches(block)
    assert _text(again, "Status") == "1"
    assert _body_data(again) == _stored_mime(inbox.server, inbox.mid)


async def test_dos11_a_sync_within_the_budget_is_answered_as_before(inbox: Inbox) -> None:
    """One Fetch, two, and two with a missing message between them, each sent by a device under
    the real budget and by another with no budget at all: the same answers, but for the nonce of
    each SyncKey, and the shape a Fetch has always had."""
    within = await Phone(inbox.server, "within").prime(inbox.fid)
    unlimited = await Phone(inbox.server, "unlimited").prime(inbox.fid)
    requests = [
        ([_fetch(inbox.mid)], ["1"]),
        ([_fetch(inbox.mid), _fetch(inbox.other)], ["1", "1"]),
        ([_fetch(inbox.other), _fetch("999999"), _fetch(inbox.mid)], ["1", "8", "1"]),
    ]
    for commands, statuses in requests:
        answer = await within.sync((inbox.fid, commands))
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(itemoperations, "MAX_ANSWER_BYTES", 1 << 60)
            twin = await unlimited.sync((inbox.fid, commands))
        assert _flat(answer) == _flat(twin)
        assert _statuses(_blocks(answer)[0]) == statuses
        fetch = _fetches(_blocks(answer)[0])[0]
        assert [child.tag for child in fetch.children] == ["ServerId", "Status", "ApplicationData"]


async def test_dos11_the_first_fetch_is_served_whole_however_big(
    inbox: Inbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With a budget smaller than any one Fetch, the first Fetch that serves anything is still
    answered whole -- a missing message before it does not use that up -- and the next is not."""
    phone = await Phone(inbox.server).prime(inbox.fid)
    monkeypatch.setattr(itemoperations, "MAX_ANSWER_BYTES", 1024)

    commands = [_fetch("999999"), _fetch(inbox.mid), _fetch(inbox.mid)]
    fetches = _fetches(_blocks(await phone.sync((inbox.fid, commands)))[0])
    assert [_text(fetch, "Status") for fetch in fetches] == ["8", "1", RETRY]
    assert _body_data(fetches[1]) == _stored_mime(inbox.server, inbox.mid)


async def test_dos11_a_sync_that_asks_for_changes_too_is_held_to_the_budget(
    inbox: Inbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Sync of a client that wants the server's changes as well as its Fetches (``GetChanges``
    1, which runs the window and boundary code the phone's ``GetChanges`` 0 skips) is held to the
    same budget."""
    phone = await Phone(inbox.server).prime(inbox.fid)
    one = await phone.fetch_bytes(inbox.fid, inbox.mid)
    monkeypatch.setattr(itemoperations, "MAX_ANSWER_BYTES", one * 5 // 2)

    commands = [_fetch(inbox.mid) for _ in range(4)]
    block = _blocks(await phone.sync((inbox.fid, commands), changes=True))[0]
    assert _statuses(block) == ["1", "1", RETRY, RETRY]


async def test_dos11_a_missing_message_is_still_status_8_once_the_budget_is_gone(
    inbox: Inbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Fetch of a ServerId the folder no longer holds serves nothing: it is the 'not found' it
    has always been, not a 'retry' that would have the client ask for a message that is gone."""
    phone = await Phone(inbox.server).prime(inbox.fid)
    monkeypatch.setattr(itemoperations, "MAX_ANSWER_BYTES", 1024)

    commands = [_fetch(inbox.mid), _fetch(inbox.mid), _fetch("999999"), _fetch(inbox.mid)]
    block = _blocks(await phone.sync((inbox.fid, commands)))[0]
    assert _statuses(block) == ["1", RETRY, "8", RETRY]


async def test_dos11_the_budget_is_shared_by_every_collection_of_the_request(
    inbox: Inbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Inbox's Fetch uses most of the budget; the Fetches of a message in Sent Items, in the
    next Collection of the same Sync, do not fit what is left. A request has one budget, not one
    per collection (which would give 1,000 collections 1,000 budgets)."""
    with session_scope(inbox.server.factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        item = deliver(session, mailbox, _message("sent one", ATTACHMENT_BYTES))
        sent_folder = folder_by_role(session, mailbox.id, SpecialFolder.SENT)
        assert sent_folder is not None
        move_item(session, item, sent_folder)
        sent_mid = str(item.mid)
        sent = str(sent_folder.fid)
    phone = await Phone(inbox.server).prime(inbox.fid, sent)
    one = await phone.fetch_bytes(inbox.fid, inbox.mid)
    monkeypatch.setattr(itemoperations, "MAX_ANSWER_BYTES", one * 3 // 2)

    answer = await phone.sync(
        (inbox.fid, [_fetch(inbox.mid)]), (sent, [_fetch(sent_mid), _fetch(sent_mid)])
    )
    first, second = _blocks(answer)
    assert _statuses(first) == ["1"]
    assert _statuses(second) == [RETRY, RETRY]


async def test_dos11_changes_and_adds_among_the_fetches_keep_their_own_answers(
    inbox: Inbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Sync of the Inbox -- a Fetch, one the budget refuses, a Change, another Fetch -- and of
    Contacts -- a Fetch of a missing message, an Add: the Change is applied (the small message is
    read), the Add is applied and answered with its ServerId and Status 1, and the Fetches are
    answered in their order, whatever the budget did to the ones around them."""
    contacts = _folder_id(inbox.server, SpecialFolder.CONTACTS)
    phone = await Phone(inbox.server).prime(inbox.fid, contacts)
    one = await phone.fetch_bytes(inbox.fid, inbox.mid)
    monkeypatch.setattr(itemoperations, "MAX_ANSWER_BYTES", one * 3 // 2)

    answer = await phone.sync(
        (
            inbox.fid,
            [_fetch(inbox.mid), _fetch(inbox.mid), _mark_read(inbox.other), _fetch(inbox.mid)],
        ),
        (contacts, [_fetch("999999"), _add_contact("cli-1")]),
    )
    mail, people = _blocks(answer)
    assert _text(mail, "Status") == "1" and _text(people, "Status") == "1"
    assert _statuses(mail) == ["1", RETRY, RETRY]
    assert [child.tag for child in _child(mail, "Responses").children] == ["Fetch"] * 3
    assert [child.tag for child in _child(people, "Responses").children] == ["Fetch", "Add"]
    assert _statuses(people) == ["8"]
    added = _child(_child(people, "Responses"), "Add")
    assert _text(added, "ClientId") == "cli-1" and _text(added, "Status") == "1"
    contact = _text(added, "ServerId")
    assert contact

    with session_scope(inbox.server.factory) as session:
        read = session.scalar(select(Item.is_read).where(Item.mid == int(inbox.other)))
        stored = session.scalar(select(Item.message_class).where(Item.mid == int(contact)))
    assert read is True
    assert stored == "IPM.Contact"


async def test_dos11_once_the_budget_is_gone_no_further_fetch_is_built(
    inbox: Inbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """100 Fetches of the message under a budget of two and a half: two are served, the third is
    built and refused, and the other 97 are answered without being built -- the work is bounded as
    well as the answer."""
    phone = await Phone(inbox.server).prime(inbox.fid)
    one = await phone.fetch_bytes(inbox.fid, inbox.mid)
    monkeypatch.setattr(itemoperations, "MAX_ANSWER_BYTES", one * 5 // 2)
    built: list[Item] = []
    build = sync.serialize_for_request

    def counting(data_class: Any, item: Item, *args: Any, **kwargs: Any) -> Element:
        built.append(item)
        return build(data_class, item, *args, **kwargs)

    monkeypatch.setattr(sync, "serialize_for_request", counting)

    answer = await phone.sync((inbox.fid, [_fetch(inbox.mid) for _ in range(ATTACK_FETCHES)]))
    assert _statuses(_blocks(answer)[0]) == ["1"] * 2 + [RETRY] * (ATTACK_FETCHES - 2)
    assert len(built) == 3


async def test_dos11_sync_counts_a_fetch_as_itemoperations_counts_it(
    inbox: Inbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One budget, one way of counting: with the budget at exactly twice what ItemOperations
    counts for a Fetch of the message, two Sync Fetches fit and the third does not; one byte less
    and only the first does."""
    phone = await Phone(inbox.server).prime(inbox.fid)
    size = itemoperations._served_bytes(
        await phone.device.fetch_item(inbox.fid, inbox.mid, body_type=4)
    )
    assert size > ATTACHMENT_BYTES

    for budget, served in ((2 * size, 2), (2 * size - 1, 1)):
        monkeypatch.setattr(itemoperations, "MAX_ANSWER_BYTES", budget)
        commands = [_fetch(inbox.mid) for _ in range(3)]
        block = _blocks(await phone.sync((inbox.fid, commands)))[0]
        assert _statuses(block) == ["1"] * served + [RETRY] * (3 - served)


async def test_dos11_the_most_fetches_a_sync_may_carry_all_fit_the_real_budget(
    inbox: Inbox,
) -> None:
    """200 Fetches (``MAX_SYNC_COMMANDS``) of an ordinary message, 16 KiB of attachment, under the
    real budget: every one is answered, as ever."""
    mid = _deliver(inbox.server, "an ordinary one", 16 * 1024)
    phone = await Phone(inbox.server).prime(inbox.fid)

    commands = [_fetch(mid) for _ in range(sync.MAX_SYNC_COMMANDS)]
    block = _blocks(await phone.sync((inbox.fid, commands)))[0]
    assert _statuses(block) == ["1"] * sync.MAX_SYNC_COMMANDS
