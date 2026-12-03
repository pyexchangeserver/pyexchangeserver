"""An EAS Sync request may carry any number of ``<Collection>`` elements.

Attacker: any account with valid credentials for its OWN mailbox. Nothing to prepare but a few
messages in its own Inbox.

``eas/commands/sync.py`` ``handle_sync`` takes every ``Collection`` child of ``Collections`` and
runs ``_serialize_collection`` on each. The command count is capped (``MAX_SYNC_COMMANDS`` = 200,
Add / Change / Delete / Fetch only) and GetItemEstimate refuses more than ``MAX_COLLECTIONS``
= 1,000 collections ([MS-ASCMD] 3.1.5.10), but Sync counts its collections nowhere. Naming the
SAME folder and the same SyncKey again and again is accepted: after the first the key is the
"previous" one, so each repeat is answered as a replay of the lost response, i.e. with the same
window of items again (up to ``WindowSize`` = 511 of them, each with the full body when the
request names no ``TruncationSize``). Everything is built into one response tree and sent when
complete, in one worker thread holding the database write transaction.

Measured here on today's code (20 messages of 2 KiB in the Inbox, ``WindowSize`` 512): a 7,906-byte
request with 100 copies of the Collection drew a 4.44 MiB answer in 3.1 s (589 times the request,
linear in the copies: 25 copies 1.11 MiB, 100 copies 4.44 MiB), and the in-process peak grows by
0.2 MiB per copy. A Collection is ~80 bytes on the wire, so 1 MiB of request is ~13,000 copies =
~600 MiB of answer and ~7 minutes of worker thread; 4 MiB is past the service's 2 GB cap. With
bigger bodies or more messages (a window holds up to 511) each copy costs proportionally more.

Secure behaviour asserted: a Sync naming one folder 1,100 times does not come back with more than
``SANE_COLLECTIONS`` = 1,000 served windows. 1,000 is the limit this server already applies to the
sibling command (``getitemestimate.MAX_COLLECTIONS``, the same [MS-ASCMD] 3.1.5.10 table). Real
clients name very few folders: the recorded real iPhone session sends ONE Collection in each of
its 61 Syncs (``tests/device/real/corpus_real``), the Apple-shaped synthetic transcripts at most 5,
so a fix with a much smaller cap passes too. The answer for the excess is the protocol's own: root
Status 15 ("too many collections", [MS-ASCMD] 2.2.3.177.17), but the test does not pin the status,
only the work done. A control proves a single Collection still syncs the messages.

A count cap alone leaves "cap x window x body size" (1,000 copies of 511 full bodies). Naming one
CollectionId twice is no valid request at all, so the fix should also answer a repeated
CollectionId once or refuse it; this test does not require that.

The controls below it pin the fix itself. A Sync of exactly 1,000 Collections is answered in full;
one past it is root Status 15 and reads nothing (the key it carried still works afterwards); a
CollectionId named again, however it is spelled, is left out and the answer is the one a request
naming it once gets (but for the nonce in each SyncKey); different folders are all answered, in
the order named.
"""

from __future__ import annotations

from collections.abc import Sequence
from email.message import EmailMessage
from pathlib import Path

from aiohttp.test_utils import TestClient
from sqlalchemy import select

from inprocess_server import Account, InProcessServer
from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.store import Folder, Mailbox, SpecialFolder, session_scope

ATTACKER = "mallory@example.com"
PASSWORD = "pw"

#: Copies of one Collection in the attack request: more than the cap.
ATTACK_COLLECTIONS = 1_100
#: The most windows a Sync may serve (see the module docstring).
SANE_COLLECTIONS = 1_000
#: Messages in the Inbox: few, so that 1,100 windows stay cheap; the cost is per window.
INBOX_MESSAGES = 2


def _message(number: int) -> bytes:
    message = EmailMessage()
    message["From"] = "sender@example.net"
    message["To"] = ATTACKER
    message["Subject"] = f"message {number}"
    message["Message-ID"] = f"<dos7-{number}@example.net>"
    message.set_content(f"body of message {number}\n" * 40)
    return message.as_bytes()


def _served_windows(response: Element | None) -> int:
    """How many Collections of a Sync answer carry Commands (a window of items)."""
    collections = response.find("Collections") if response is not None else None
    if collections is None:
        return 0
    return sum(
        1
        for collection in collections.children
        if collection.tag == "Collection" and collection.find("Commands") is not None
    )


async def test_dos7_sync_does_not_serve_one_folder_an_unbounded_number_of_times(
    tmp_path: Path,
) -> None:
    """One Sync naming the Inbox 1,100 times: at most 1,000 windows come back."""
    async with InProcessServer(tmp_path, [Account(ATTACKER, PASSWORD)]) as server:
        with session_scope(server.factory) as session:
            mailbox = session.scalar(select(Mailbox))
            assert mailbox is not None
            inbox = session.scalar(
                select(Folder.fid).where(
                    Folder.mailbox_id == mailbox.id,
                    Folder.special_role == SpecialFolder.INBOX.value,
                )
            )
            assert inbox is not None
            fid = str(inbox)
            for number in range(INBOX_MESSAGES):
                deliver(session, mailbox, _message(number))
        http = server.http()

        # Control: one Collection of a primed device syncs the messages, so the failure below is
        # the missing cap and not the setup.
        honest = EasClient(http, username=ATTACKER, password=PASSWORD, device_id="honest")
        await honest.folder_sync("0")
        key = (await honest.sync(fid, "0")).find("SyncKey")
        assert key is not None and key.text
        synced = await honest.sync(fid, key.text)
        commands = synced.find("Commands")
        assert commands is not None
        assert sum(1 for child in commands.children if child.tag == "Add") == INBOX_MESSAGES

        # The attack: a second device, primed once, then ONE request with the same Collection
        # (same CollectionId, same SyncKey) 1,100 times.
        attacker = EasClient(http, username=ATTACKER, password=PASSWORD, device_id="attacker")
        await attacker.folder_sync("0")
        primed = (await attacker.sync(fid, "0")).find("SyncKey")
        assert primed is not None and primed.text
        request = Element("AirSync", "Sync")
        collections = request.add(Element("AirSync", "Collections"))
        for _ in range(ATTACK_COLLECTIONS):
            collection = collections.add(Element("AirSync", "Collection"))
            collection.add(Element("AirSync", "SyncKey", text=primed.text))
            collection.add(Element("AirSync", "CollectionId", text=fid))
            collection.add(Element("AirSync", "GetChanges", text="1"))
        served = _served_windows(await attacker.send("Sync", request))

    assert served <= SANE_COLLECTIONS, (
        f"one Sync naming the same folder {ATTACK_COLLECTIONS} times came back with {served} "
        f"served windows (a sane per-request cap is {SANE_COLLECTIONS}); each copy is ~80 bytes of "
        "request and costs a whole window of items in the answer (589x measured with 20 messages "
        "of 2 KiB), built in memory in one worker thread that holds the database write lock"
    )


def _sync_request(collections: Sequence[tuple[str, str]]) -> Element:
    """A Sync naming each ``(CollectionId, SyncKey)`` pair in order, as the attack above does."""
    request = Element("AirSync", "Sync")
    holder = request.add(Element("AirSync", "Collections"))
    for collection_id, sync_key in collections:
        collection = holder.add(Element("AirSync", "Collection"))
        collection.add(Element("AirSync", "SyncKey", text=sync_key))
        collection.add(Element("AirSync", "CollectionId", text=collection_id))
        if sync_key != "0":  # GetChanges on a priming key is itself a protocol error
            collection.add(Element("AirSync", "GetChanges", text="1"))
    return request


def _folder_id(server: InProcessServer, role: SpecialFolder) -> str:
    with session_scope(server.factory) as session:
        fid = session.scalar(select(Folder.fid).where(Folder.special_role == role.value))
        assert fid is not None
        return str(fid)


def _deliver_messages(server: InProcessServer, first: int, count: int) -> None:
    with session_scope(server.factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        for number in range(first, first + count):
            deliver(session, mailbox, _message(number))


async def _primed(http: TestClient, device_id: str, *folders: str) -> tuple[EasClient, list[str]]:
    """A device that has primed each of ``folders`` (Sync with SyncKey 0), and the keys it got."""
    device = EasClient(http, username=ATTACKER, password=PASSWORD, device_id=device_id)
    await device.folder_sync("0")
    keys = []
    for fid in folders:
        key = (await device.sync(fid, "0")).find("SyncKey")
        assert key is not None and key.text
        keys.append(key.text)
    return device, keys


def _answered(response: Element | None) -> list[Element]:
    """The ``Collection`` blocks of a Sync answer, in order."""
    assert response is not None
    collections = response.find("Collections")
    assert collections is not None
    return [child for child in collections.children if child.tag == "Collection"]


def _status(element: Element) -> str | None:
    status = element.find("Status")
    return status.text if status is not None else None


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


def _collection_ids(blocks: Sequence[Element]) -> list[str | None]:
    ids = []
    for block in blocks:
        collection_id = block.find("CollectionId")
        assert collection_id is not None
        ids.append(collection_id.text)
    return ids


def _added(collection: Element) -> int:
    commands = collection.find("Commands")
    return sum(1 for child in commands.children if child.tag == "Add") if commands else 0


async def test_dos7_sync_at_the_cap_is_answered_in_full(tmp_path: Path) -> None:
    """1,000 Collections -- the Inbox with its real key and 999 folders that do not exist -- come
    back as 1,000 blocks: the Inbox's with its messages, the others Status 12."""
    async with InProcessServer(tmp_path, [Account(ATTACKER, PASSWORD)]) as server:
        _deliver_messages(server, 0, INBOX_MESSAGES)
        inbox = _folder_id(server, SpecialFolder.INBOX)
        device, (key,) = await _primed(server.http(), "at-the-cap", inbox)
        unknown = [(str(900_000 + number), "0") for number in range(SANE_COLLECTIONS - 1)]
        response = await device.send("Sync", _sync_request([(inbox, key), *unknown]))

    assert response is not None and response.find("Status") is None  # no root failure
    answered = _answered(response)
    assert len(answered) == SANE_COLLECTIONS
    assert _status(answered[0]) == "1" and _added(answered[0]) == INBOX_MESSAGES
    assert {_status(block) for block in answered[1:]} == {"12"}


async def test_dos7_sync_over_the_cap_is_status_15_and_reads_nothing(tmp_path: Path) -> None:
    """One Collection past the cap is the root Status 15 ([MS-ASCMD] 2.2.3.177.17) and nothing
    else, and the Inbox key that rode in it was not used: it still delivers the messages."""
    async with InProcessServer(tmp_path, [Account(ATTACKER, PASSWORD)]) as server:
        _deliver_messages(server, 0, INBOX_MESSAGES)
        inbox = _folder_id(server, SpecialFolder.INBOX)
        device, (key,) = await _primed(server.http(), "over-the-cap", inbox)
        unknown = [(str(900_000 + number), "0") for number in range(SANE_COLLECTIONS)]
        refused = await device.send("Sync", _sync_request([(inbox, key), *unknown]))
        delivered = await device.sync(inbox, key)

    assert refused is not None
    assert [(child.tag, child.text) for child in refused.children] == [("Status", "15")]
    assert _added(delivered) == INBOX_MESSAGES


async def test_dos7_a_repeated_collection_is_answered_once(tmp_path: Path) -> None:
    """The Inbox named four times -- as ``5``, ``05``, `` 5 `` and ``5`` again -- draws the very
    answer one mention draws (but for the key's nonce), and the key in it is the one the server
    holds."""
    async with InProcessServer(tmp_path, [Account(ATTACKER, PASSWORD)]) as server:
        _deliver_messages(server, 0, INBOX_MESSAGES)
        inbox = _folder_id(server, SpecialFolder.INBOX)
        http = server.http()
        once_device, (once_key,) = await _primed(http, "names-it-once", inbox)
        many_device, (many_key,) = await _primed(http, "names-it-often", inbox)
        spellings = [inbox, f"0{inbox}", f" {inbox} ", inbox]
        once = await once_device.send("Sync", _sync_request([(inbox, once_key)]))
        often = await many_device.send(
            "Sync", _sync_request([(spelling, many_key) for spelling in spellings])
        )

        assert len(_answered(often)) == 1
        assert often is not None and once is not None
        assert _flat(often) == _flat(once)

        # The key it was handed is the one the server holds: a later message arrives exactly once.
        _deliver_messages(server, INBOX_MESSAGES, 1)
        key = _answered(often)[0].find("SyncKey")
        assert key is not None and key.text
        later = await many_device.sync(inbox, key.text)
    assert _added(later) == 1


async def test_dos7_spelling_a_collection_another_way_does_not_serve_it_again(
    tmp_path: Path,
) -> None:
    """Sync state is kept per CollectionId text, so ``5``, ``05`` and ``005`` can each be primed and
    hold a key of their own. Named together, each with its own key, they are still the Inbox: it
    is answered once, for the first spelling."""
    async with InProcessServer(tmp_path, [Account(ATTACKER, PASSWORD)]) as server:
        _deliver_messages(server, 0, INBOX_MESSAGES)
        inbox = _folder_id(server, SpecialFolder.INBOX)
        spellings = [inbox, f"0{inbox}", f"00{inbox}"]
        device = EasClient(server.http(), username=ATTACKER, password=PASSWORD, device_id="phone")
        await device.folder_sync("0")
        keys = []
        for spelling in spellings:
            primed = _answered(await device.send("Sync", _sync_request([(spelling, "0")])))
            key = primed[0].find("SyncKey")
            assert key is not None and key.text
            keys.append(key.text)
        response = await device.send("Sync", _sync_request(list(zip(spellings, keys, strict=True))))

    answered = _answered(response)
    assert _collection_ids(answered) == [inbox]
    assert _added(answered[0]) == INBOX_MESSAGES


async def test_dos7_different_collections_are_each_answered_in_order(tmp_path: Path) -> None:
    """Folders that differ are not repeats: Inbox, Sent Items and the Inbox again come back as the
    Inbox's block then Sent Items', each as primed, and the recipient cache is answered once."""
    async with InProcessServer(tmp_path, [Account(ATTACKER, PASSWORD)]) as server:
        inbox = _folder_id(server, SpecialFolder.INBOX)
        sent = _folder_id(server, SpecialFolder.SENT)
        device = EasClient(server.http(), username=ATTACKER, password=PASSWORD, device_id="phone")
        await device.folder_sync("0")
        response = await device.send(
            "Sync",
            _sync_request([(inbox, "0"), ("RI", "0"), (sent, "0"), (inbox, "0"), ("RI", "0")]),
        )

    answered = _answered(response)
    assert _collection_ids(answered) == [inbox, "RI", sent]
    assert {_status(block) for block in answered} == {"1"}
