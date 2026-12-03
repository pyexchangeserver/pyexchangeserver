"""One EAS ItemOperations request may make the server serve any number of bytes.

Attacker: any account with valid credentials for its OWN mailbox, holding one attachment: the
largest the server stores is ~24 MiB (the 32 MiB inbound message limit less base64), and mailing
oneself one is ordinary use.

``eas/commands/itemoperations.py`` ``handle_item_operations`` caps the NUMBER of operations
(``MAX_OPERATIONS`` = 100, [MS-ASCMD] 3.1.5.10, root Status 11 above it) but not what they add up
to. ``_fetch_attachment`` without an ``Options > Range`` reads the whole file, base64-encodes it
and keeps the text in the response tree; nothing dedupes or totals the fetches, so 100 Fetches of
one file are 100 copies, encoded to WBXML and sent only when the last is done. An item Fetch with
a MIME ``BodyPreference`` (Type 4) does the same with the whole message.

Measured on this code: 40 Fetches of one 256 KiB attachment in a 1,006-byte request all succeed
and peak at 50.5 MiB for the 10 MiB asked (5 times; server and test client share the process);
100 item Fetches with a Type 4 (MIME) body of the same message peak at 128 MiB; and the first test
below (100 Fetches of a 1 MiB file, a 2.4 KB request, 100 MiB of data back) takes the test
process to 593 MB resident. The cost is linear in fetches x file size, so 100 Fetches of a 24 MiB
attachment ask for 2.4 GB, several times the service's 2 GB cap.

Secure behaviour asserted: ONE ItemOperations request for 100 copies of a 1 MiB attachment (100
MiB asked for, the 100 operations the server accepts) is not answered with more than
``SANE_RESPONSE_BYTES`` = 64 MiB of attachment data, and the same for 100 Fetches of the message
itself with a MIME body. 64 MiB is the server's own request-body cap
(``config.DEFAULT_HTTP_MAX_BODY_BYTES``) and twice the largest message it accepts, so any single
file or message a client can legitimately fetch fits with room to spare; the plan's wording is
"bytes per ItemOperations request" and any cap at or below this figure passes, as does answering
a repeated FileReference or ServerId once. If the fix chooses a cap above 64 MiB, raise the attack
and the bound together. The size is read off the wire (base64 is 4/3 of an attachment; a MIME
body is text), so the tests do not decode a 140 MB answer. The second test is the item half of
the same cap: a fix that totals only attachment bytes leaves it open. A control in each proves
one Fetch still works.

The controls below them pin the fix itself. A request whose Fetches fit the budget is answered
byte for byte as it is with no budget at all; past it the Fetch that would take the total over,
and every one after it, is Status 11 ([MS-ASCMD] 2.2.3.177.8, "the requested data size is too
large") and is not even built; item bodies and attachments share the one budget; the first Fetch
that serves anything is served whole whatever its size, so that a lone big attachment is never
refused for its size; and the largest attachment a received message can hold (about 24 MiB once
base64 is paid for) comes back whole under the real budget.
"""

from __future__ import annotations

import base64
from collections.abc import AsyncIterator
from email.message import EmailMessage
from pathlib import Path
from typing import NamedTuple
from urllib.parse import quote

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

import schema_validation
from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.commands import itemoperations
from pyexchangeserver.eas.commands.base import EasContext
from pyexchangeserver.eas.query import EasQuery, build_base64_query
from pyexchangeserver.eas.transport import EAS_PATH, WBXML_CONTENT_TYPE, build_eas_app
from pyexchangeserver.eas.wbxml import Element, encode
from pyexchangeserver.store import (
    Attachment,
    Folder,
    Mailbox,
    SpecialFolder,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

ATTACKER = "mallory@example.com"
PASSWORD = "pw"

#: One ordinary attachment, far smaller than the 24 MiB the server can hold.
ATTACHMENT_BYTES = 1024 * 1024
#: The most operations the server accepts in one request (``itemoperations.MAX_OPERATIONS``).
ATTACK_FETCHES = 100
#: The most data one request may be answered with (see the module docstring).
SANE_RESPONSE_BYTES = 64 * 1024 * 1024


class Seed(NamedTuple):
    reference: str  # the attachment's FileReference, "mid:attach_number"
    fid: str  # the Inbox's CollectionId
    mid: str  # the message's ServerId


Fixture = tuple[sessionmaker[Session], TestClient, Seed]


@pytest_asyncio.fixture
async def eas(tmp_path: Path) -> AsyncIterator[Fixture]:
    """An EAS app whose one user holds one message with a 1 MiB attachment."""
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'eas.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ATTACKER, PASSWORD)
    message = EmailMessage()
    message["From"] = ATTACKER
    message["To"] = ATTACKER
    message["Subject"] = "one attachment"
    message.set_content("see attached")
    message.add_attachment(
        bytes(range(256)) * (ATTACHMENT_BYTES // 256),
        maintype="application",
        subtype="octet-stream",
        filename="blob.bin",
    )
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        item = deliver(session, mailbox, message.as_bytes())
        attachment = session.scalar(select(Attachment).where(Attachment.item_id == item.id))
        assert attachment is not None
        inbox = session.scalar(
            select(Folder.fid).where(
                Folder.mailbox_id == mailbox.id, Folder.special_role == SpecialFolder.INBOX.value
            )
        )
        assert inbox is not None
        seed = Seed(f"{item.mid}:{attachment.attach_number}", str(inbox), str(item.mid))
    client = TestClient(TestServer(build_eas_app(factory)))
    await client.start_server()
    try:
        yield factory, client, seed
    finally:
        await client.close()
        engine.dispose()


def _attachment_fetches(reference: str, count: int) -> bytes:
    """An ItemOperations request body: ``count`` whole-file Fetches of one FileReference."""
    request = Element("ItemOperations", "ItemOperations")
    for _ in range(count):
        fetch = request.add(Element("ItemOperations", "Fetch"))
        fetch.add(Element("ItemOperations", "Store", text="Mailbox"))
        fetch.add(Element("AirSyncBase", "FileReference", text=reference))
    return encode(request)


def _item_fetches(fid: str, mid: str, count: int) -> bytes:
    """An ItemOperations request body: ``count`` Fetches of one message with its MIME body."""
    request = Element("ItemOperations", "ItemOperations")
    for _ in range(count):
        fetch = request.add(Element("ItemOperations", "Fetch"))
        fetch.add(Element("ItemOperations", "Store", text="Mailbox"))
        fetch.add(Element("AirSync", "CollectionId", text=fid))
        fetch.add(Element("AirSync", "ServerId", text=mid))
        options = fetch.add(Element("ItemOperations", "Options"))
        options.add(Element("AirSync", "MIMESupport", text="2"))  # MIME for all messages
        options.add(Element("AirSyncBase", "BodyPreference")).add(
            Element("AirSyncBase", "Type", text="4")
        )
    return encode(request)


async def _answer_size(client: TestClient, body: bytes) -> int:
    """POST an ItemOperations body as the signed-in account; the answer's size on the wire."""
    query = build_base64_query(
        EasQuery(
            command="ItemOperations",
            device_id="TestDevice1",
            device_type="TestClient",
            protocol_version="16.1",
        )
    )
    token = base64.b64encode(f"{ATTACKER}:{PASSWORD}".encode()).decode("ascii")
    response = await client.post(
        f"{EAS_PATH}?{quote(query, safe='')}",
        data=body,
        headers={"Authorization": f"Basic {token}", "Content-Type": WBXML_CONTENT_TYPE},
    )
    assert response.status == 200
    return len(await response.read())


async def test_dos8_one_itemoperations_request_does_not_serve_unbounded_attachment_bytes(
    eas: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """100 Fetches of one 1 MiB file (100 MiB asked for): at most 64 MiB of it comes back."""
    _factory, client, seed = eas
    # The answer is schema-valid; validating 133 MB of it in-process would only add memory.
    monkeypatch.setattr(schema_validation.HOOK, "enabled", False)

    # Control: one Fetch of the file works and returns all of it, so the failure below is the
    # missing byte cap and not the setup.
    fetched = await EasClient(client, username=ATTACKER, password=PASSWORD).fetch_attachment(
        seed.reference
    )
    properties = fetched.find("Properties")
    assert properties is not None
    data = properties.find("Data")
    assert data is not None and data.text is not None
    assert len(data.text) == (ATTACHMENT_BYTES + 2) // 3 * 4
    del data, properties, fetched

    # base64 is 4/3 of the data; the WBXML framing is a few KB.
    wire = await _answer_size(client, _attachment_fetches(seed.reference, ATTACK_FETCHES))
    served = wire * 3 // 4

    asked = ATTACK_FETCHES * ATTACHMENT_BYTES // 1024 // 1024
    assert served <= SANE_RESPONSE_BYTES, (
        f"one ItemOperations request of {ATTACK_FETCHES} Fetches of a "
        f"{ATTACHMENT_BYTES // 1024 // 1024} MiB attachment ({asked} MiB asked for) was answered "
        f"with {served / 1024 / 1024:.0f} MiB of attachment data (a sane ceiling is "
        f"{SANE_RESPONSE_BYTES // 1024 // 1024} MiB); the request is ~2.4 KB, the answer is "
        "built in memory (several times its size at peak) and only the operation count is capped"
    )


async def test_dos8_one_itemoperations_request_does_not_serve_unbounded_message_bodies(
    eas: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """100 Fetches of one message with a MIME body (~140 MB asked for): at most 64 MiB."""
    _factory, client, seed = eas
    monkeypatch.setattr(schema_validation.HOOK, "enabled", False)

    # Control: one Fetch of the message works.
    fetched = await EasClient(client, username=ATTACKER, password=PASSWORD).fetch_item(
        seed.fid, seed.mid, body_type=4
    )
    status = fetched.find("Status")
    assert status is not None and status.text == "1"
    del fetched

    served = await _answer_size(client, _item_fetches(seed.fid, seed.mid, ATTACK_FETCHES))

    assert served <= SANE_RESPONSE_BYTES, (
        f"one ItemOperations request of {ATTACK_FETCHES} Fetches of one message with a MIME body "
        f"was answered with {served / 1024 / 1024:.0f} MiB (a sane ceiling is "
        f"{SANE_RESPONSE_BYTES // 1024 // 1024} MiB); only the operation count is capped"
    )


#: The budget the small-budget controls run under, in place of ``itemoperations.MAX_ANSWER_BYTES``:
#: two of the Fetches below (about 1.4 MB each) fit, a third does not.
SMALL_BUDGET = 3 * 1024 * 1024
#: The largest attachment a received message can hold: the 32 MiB the SMTP listener takes, less
#: base64 (and its line breaks), to the MiB.
LARGEST_ATTACHMENT_BYTES = 24 * 1024 * 1024


def _file_bytes(size: int) -> bytes:
    return bytes(range(256)) * (size // 256)


def _seed_attachment(factory: sessionmaker[Session], size: int, subject: str) -> Seed:
    """Deliver one more message to the account, with an attachment of ``size`` bytes. The stored
    file is widened after delivery: parsing a 34 MiB message would only add seconds."""
    message = EmailMessage()
    message["From"] = ATTACKER
    message["To"] = ATTACKER
    message["Subject"] = subject
    message.set_content("see attached")
    message.add_attachment(
        b"placeholder", maintype="application", subtype="octet-stream", filename="big.bin"
    )
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        item = deliver(session, mailbox, message.as_bytes())
        attachment = session.scalar(select(Attachment).where(Attachment.item_id == item.id))
        assert attachment is not None
        attachment.content = _file_bytes(size)
        attachment.size = size
        inbox = session.scalar(
            select(Folder.fid).where(
                Folder.mailbox_id == mailbox.id, Folder.special_role == SpecialFolder.INBOX.value
            )
        )
        assert inbox is not None
        return Seed(f"{item.mid}:{attachment.attach_number}", str(inbox), str(item.mid))


def _attachment_fetch(reference: str, range_: str | None = None) -> Element:
    fetch = Element("ItemOperations", "Fetch")
    fetch.add(Element("ItemOperations", "Store", text="Mailbox"))
    fetch.add(Element("AirSyncBase", "FileReference", text=reference))
    if range_ is not None:
        fetch.add(Element("ItemOperations", "Options")).add(
            Element("ItemOperations", "Range", text=range_)
        )
    return fetch


def _item_fetch(fid: str, mid: str) -> Element:
    """A Fetch of one message with its MIME body, as ``_item_fetches`` asks for it."""
    fetch = Element("ItemOperations", "Fetch")
    fetch.add(Element("ItemOperations", "Store", text="Mailbox"))
    fetch.add(Element("AirSync", "CollectionId", text=fid))
    fetch.add(Element("AirSync", "ServerId", text=mid))
    options = fetch.add(Element("ItemOperations", "Options"))
    options.add(Element("AirSync", "MIMESupport", text="2"))
    options.add(Element("AirSyncBase", "BodyPreference")).add(
        Element("AirSyncBase", "Type", text="4")
    )
    return fetch


async def _answer(client: TestClient, *fetches: Element) -> tuple[Element, list[Element]]:
    """Send one ItemOperations request of these Fetches: the answer and its Fetches in order."""
    request = Element("ItemOperations", "ItemOperations")
    for fetch in fetches:
        request.add(fetch)
    answer = await EasClient(client, username=ATTACKER, password=PASSWORD).send(
        "ItemOperations", request
    )
    assert answer is not None
    results = answer.find("Response")
    return answer, [] if results is None else [c for c in results.children if c.tag == "Fetch"]


def _text(element: Element, tag: str) -> str | None:
    child = element.find(tag)
    assert child is not None
    return child.text


def _status(element: Element) -> str | None:
    return _text(element, "Status")


def _data(fetch: Element) -> bytes:
    properties = fetch.find("Properties")
    assert properties is not None
    data = properties.find("Data")
    assert data is not None and data.text is not None
    return base64.b64decode(data.text)


async def test_dos8_a_request_within_the_budget_is_answered_as_before(
    eas: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An attachment, the message's MIME, a missing message, a bad FileReference and a Range come
    back as they do with no budget at all, byte for byte and in the order sent."""
    _factory, client, seed = eas
    fetches = [
        _attachment_fetch(seed.reference),
        _item_fetch(seed.fid, seed.mid),
        _item_fetch(seed.fid, "999999"),
        _attachment_fetch(f"{seed.mid}:99"),
        _attachment_fetch(seed.reference, "0-9"),
    ]
    answer, results = await _answer(client, *fetches)
    monkeypatch.setattr(itemoperations, "MAX_ANSWER_BYTES", 1 << 60)
    unlimited, _ = await _answer(client, *fetches)

    assert encode(answer) == encode(unlimited)
    assert [_status(fetch) for fetch in results] == ["1", "1", "6", "15", "1"]
    assert _data(results[0]) == _file_bytes(ATTACHMENT_BYTES)
    assert _data(results[4]) == bytes(range(10))


async def test_dos8_the_fetch_past_the_budget_and_all_after_it_are_status_11(
    eas: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The third Fetch of the file takes the total past the budget: it is Status 11 with its
    FileReference, and so are the tiny Range Fetch and the message Fetch behind it. The request
    itself is still Status 1, and the refused Fetch asked for again alone is served whole."""
    _factory, client, seed = eas
    monkeypatch.setattr(itemoperations, "MAX_ANSWER_BYTES", SMALL_BUDGET)

    answer, results = await _answer(
        client,
        _attachment_fetch(seed.reference),
        _attachment_fetch(seed.reference),
        _attachment_fetch(seed.reference),
        _attachment_fetch(seed.reference, "0-9"),  # tiny, but the budget is gone for good
        _item_fetch(seed.fid, seed.mid),
    )
    assert _status(answer) == "1"
    assert [_status(fetch) for fetch in results] == ["1", "1", "11", "11", "11"]
    assert [child.tag for child in results[2].children] == ["Status", "FileReference"]
    assert _text(results[2], "FileReference") == seed.reference
    assert [child.tag for child in results[3].children] == ["Status", "FileReference"]
    assert [child.tag for child in results[4].children] == ["Status"]  # as a Status 6 answer is

    _answer_again, again = await _answer(client, _attachment_fetch(seed.reference))
    assert _status(again[0]) == "1"
    assert _data(again[0]) == _file_bytes(ATTACHMENT_BYTES)


async def test_dos8_item_bodies_and_attachments_share_one_budget(
    eas: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A message's MIME and a file of the same size fit the budget together; another MIME does not.
    A fix that counted only attachment bytes would answer all three."""
    _factory, client, seed = eas
    monkeypatch.setattr(itemoperations, "MAX_ANSWER_BYTES", SMALL_BUDGET)

    _answer_all, results = await _answer(
        client,
        _item_fetch(seed.fid, seed.mid),
        _attachment_fetch(seed.reference),
        _item_fetch(seed.fid, seed.mid),
    )
    assert [_status(fetch) for fetch in results] == ["1", "1", "11"]
    assert results[2].find("Properties") is None


async def test_dos8_the_first_fetch_is_served_whole_however_big(
    eas: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With a budget smaller than any one Fetch, the first Fetch that serves anything is still
    answered whole -- a bad FileReference before it does not use that up -- and the next is not."""
    _factory, client, seed = eas
    monkeypatch.setattr(itemoperations, "MAX_ANSWER_BYTES", 1024)

    _answer_all, results = await _answer(
        client,
        _attachment_fetch(f"{seed.mid}:99"),
        _attachment_fetch(seed.reference),
        _attachment_fetch(seed.reference),
    )
    assert [_status(fetch) for fetch in results] == ["15", "1", "11"]
    assert _data(results[1]) == _file_bytes(ATTACHMENT_BYTES)


async def test_dos8_once_the_budget_is_gone_no_further_fetch_is_built(
    eas: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """100 Fetches of the file under the small budget: two are served, the third is built and
    refused, and the other 97 are answered without being built -- the work is bounded as well."""
    _factory, client, seed = eas
    monkeypatch.setattr(itemoperations, "MAX_ANSWER_BYTES", SMALL_BUDGET)
    built: list[str] = []
    build = itemoperations._fetch_attachment

    def counting(ctx: EasContext, fetch: Element, file_ref: str, response: Element) -> None:
        built.append(file_ref)
        build(ctx, fetch, file_ref, response)

    monkeypatch.setattr(itemoperations, "_fetch_attachment", counting)

    _answer_all, results = await _answer(
        client, *[_attachment_fetch(seed.reference) for _ in range(100)]
    )
    assert [_status(fetch) for fetch in results] == ["1"] * 2 + ["11"] * 98
    assert len(built) == 3


async def test_dos8_the_largest_attachment_a_message_can_hold_comes_back_whole(
    eas: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One Fetch of a 24 MiB attachment, under the real budget: all of it, byte for byte."""
    factory, client, _seed = eas
    # 32 MB of answer; it is schema-valid, and validating it in-process would only add memory.
    monkeypatch.setattr(schema_validation.HOOK, "enabled", False)
    seed = _seed_attachment(factory, LARGEST_ATTACHMENT_BYTES, "the biggest file")

    fetched = await EasClient(client, username=ATTACKER, password=PASSWORD).fetch_attachment(
        seed.reference
    )
    assert _status(fetched) == "1"
    data = _data(fetched)
    assert len(data) == LARGEST_ATTACHMENT_BYTES
    assert data == _file_bytes(LARGEST_ATTACHMENT_BYTES)
