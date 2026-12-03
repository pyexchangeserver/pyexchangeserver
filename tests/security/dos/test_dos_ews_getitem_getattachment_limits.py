"""What the id cap of GetItem / GetAttachment leaves, and the controls around it.

``test_dos_ews_getitem_getattachment_fanout.py`` is the attack side of the id cap (3000 repeats of
one id, at most 1000 served). This file pins the rest of the approved fix:

* a request at the cap (1000 ids) is answered in full, one message per id;
* the ids past the cap are not dropped and not served: each gets an Error message of its own,
  ``ErrorBatchProcessingStopped`` ([MS-OXWSCDATA]: "the web service stopped processing the
  remaining items in the request"), so the client still matches answers to ids by position;
* the cap on ids does not bound the answer in bytes (1000 ids of a 1 MiB attachment are 1.3 GiB of
  base64; of the 24 MiB the server can hold, 32 GB, more than the service's 2 GB cap), so the
  answer being built has a budget of 64 MiB as well: once the messages built so far come to it,
  the remaining ids get the same Error message. The message that takes the answer past the budget
  is kept, so a single item (at most ~43 MiB as base64 MIME content) is always served.

The numbers are pinned here on purpose: 1000 is above the about 416 ids macOS Mail names in one
GetItem of its first sync of a large folder (seen on a real Mac: with a cap of 100 the ids past it
were answered ErrorBatchProcessingStopped and Mail never asked for them again, so those messages
never appeared), and above exchangelib's default chunk of 100; 64 MiB is the figure planned for EAS
ItemOperations, the server's own request-body cap.

GetFolder takes the same cap and budget (its answers are small, so the budget is only ever a
backstop there): a folder id may be repeated like any other, and every repeat is another answer.
Its stopped answer keeps the ``<m:Folders/>`` its errors always carried.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from email.message import EmailMessage
from pathlib import Path
from xml.etree.ElementTree import Element, tostring

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.delivery import deliver
from pyexchangeserver.ews.attachments import encode_attachment_id
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.items import encode_item_id
from pyexchangeserver.ews.operations import base
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    Attachment,
    Mailbox,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

OWNER = "mallory@example.com"

#: Ids per request that are answered (the approved cap), and bytes of answer built (see above).
ID_CAP = 1000
ANSWER_BYTES = 64 * 1024 * 1024

STOPPED = ("Error", "ErrorBatchProcessingStopped")
SERVED = ("Success", "NoError")

Fixture = tuple[sessionmaker[Session], TestClient]


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'ews.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, OWNER, "pw")
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()
        engine.dispose()


def _owner(client: TestClient) -> EwsClient:
    return EwsClient(client, username=OWNER, password="pw")


def _deliver(factory: sessionmaker[Session], *, attachment: int = 0, text: str = "x") -> str:
    """One message in the owner's Inbox, with an ``attachment``-byte attachment when it is not 0;
    the ItemId, or (with an attachment) the AttachmentId."""
    message = EmailMessage()
    message["From"] = OWNER
    message["To"] = OWNER
    message["Subject"] = "limits"
    message.set_content(text)
    if attachment:
        message.add_attachment(
            os.urandom(attachment),
            maintype="application",
            subtype="octet-stream",
            filename="blob.bin",
        )
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        item = deliver(session, mailbox, message.as_bytes())
        if not attachment:
            return encode_item_id(mailbox.id, item.mid)
        row = session.scalar(select(Attachment).where(Attachment.item_id == item.id))
        assert row is not None
        return encode_attachment_id(mailbox.id, item.mid, row.attach_number)


def _outcomes(messages: list[Element]) -> list[tuple[str, str]]:
    """``(ResponseClass, ResponseCode)`` of each response message, in order."""
    return [
        (message.get("ResponseClass", ""), message.findtext(f"{{{NS_M}}}ResponseCode") or "")
        for message in messages
    ]


# --------------------------------------------------------------------------- #
# The id cap: at the cap, past the cap
# --------------------------------------------------------------------------- #


async def test_getattachment_at_the_cap_answers_every_id(ews: Fixture) -> None:
    factory, client = ews
    attachment_id = _deliver(factory, attachment=1024)
    messages = await _owner(client).get_attachment(*[attachment_id] * ID_CAP)
    assert _outcomes(messages) == [SERVED] * ID_CAP


async def test_getitem_at_the_cap_answers_every_id(ews: Fixture) -> None:
    factory, client = ews
    item_id = _deliver(factory)
    messages = await _owner(client).get_item(*[item_id] * ID_CAP, shape="IdOnly")
    assert _outcomes(messages) == [SERVED] * ID_CAP


async def test_getattachment_ids_past_the_cap_each_get_a_stopped_message(ews: Fixture) -> None:
    """One answer per id, in order: 1000 served, then the rest stopped -- also an id that names
    nothing (it is not looked up, so it is not ErrorInvalidAttachmentId)."""
    factory, client = ews
    attachment_id = _deliver(factory, attachment=1024)
    ids = [attachment_id] * ID_CAP + [attachment_id, "not-an-attachment-id", attachment_id]
    messages = await _owner(client).get_attachment(*ids)
    assert _outcomes(messages) == [SERVED] * ID_CAP + [STOPPED] * 3
    stopped = messages[-1]
    assert stopped.findtext(f"{{{NS_M}}}MessageText")
    assert stopped.find(f"{{{NS_M}}}Attachments") is not None  # the member the schema requires


async def test_getitem_ids_past_the_cap_each_get_a_stopped_message(ews: Fixture) -> None:
    factory, client = ews
    item_id = _deliver(factory)
    ids = [item_id] * ID_CAP + [item_id, "not-an-item-id", item_id]
    messages = await _owner(client).get_item(*ids, shape="IdOnly")
    assert _outcomes(messages) == [SERVED] * ID_CAP + [STOPPED] * 3
    assert messages[-1].findtext(f"{{{NS_M}}}MessageText")
    assert messages[-1].find(f"{{{NS_M}}}Items") is not None


async def test_a_short_request_is_answered_id_by_id_as_before(ews: Fixture) -> None:
    """A bad id in a batch still fails alone, with the code it always had."""
    factory, client = ews
    attachment_id = _deliver(factory, attachment=1024)
    item_id = _deliver(factory)
    owner = _owner(client)
    assert _outcomes(await owner.get_attachment(attachment_id, "bad", attachment_id)) == [
        SERVED,
        ("Error", "ErrorInvalidAttachmentId"),
        SERVED,
    ]
    assert _outcomes(await owner.get_item(item_id, "bad", item_id, shape="IdOnly")) == [
        SERVED,
        ("Error", "ErrorInvalidIdMalformed"),
        SERVED,
    ]


# --------------------------------------------------------------------------- #
# The byte budget
# --------------------------------------------------------------------------- #


async def test_getattachment_stops_serving_once_the_answer_reaches_the_budget(
    ews: Fixture,
) -> None:
    """1000 ids (the cap) of ONE 1 MiB attachment: 1.3 GiB of base64 asked for, 64 MiB built.

    With only the id cap this request is answered in full (all 1000 Success)."""
    factory, client = ews
    size = 1024 * 1024
    attachment_id = _deliver(factory, attachment=size)
    messages = await _owner(client).get_attachment(*[attachment_id] * ID_CAP)
    outcomes = _outcomes(messages)

    served = outcomes.count(SERVED)
    assert outcomes == [SERVED] * served + [STOPPED] * (ID_CAP - served)
    per_message = 4 * ((size + 2) // 3)  # the base64 of the attachment
    contents = [message.findtext(f".//{{{NS_T}}}Content") or "" for message in messages[:served]]
    assert {len(text) for text in contents} == {per_message}
    # The budget was used up before the last served message started, and not stopped short of.
    assert (served - 1) * per_message < ANSWER_BYTES
    assert served * per_message + 4096 * served >= ANSWER_BYTES
    assert 0 < served < ID_CAP


async def test_getitem_mime_content_stops_serving_once_the_answer_reaches_the_budget(
    ews: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same budget for GetItem with IncludeMimeContent (a small one, to keep the test light)."""
    factory, client = ews
    item_id = _deliver(factory, text=os.urandom(64 * 1024).hex())  # ~128 KiB of text
    monkeypatch.setattr(base, "MAX_ANSWER_BYTES", 600_000)
    messages = await _owner(client).get_item(*[item_id] * 20, shape="IdOnly", include_mime=True)
    outcomes = _outcomes(messages)
    served = outcomes.count(SERVED)
    assert 1 < served < 20
    assert outcomes == [SERVED] * served + [STOPPED] * (20 - served)


async def test_a_single_item_over_the_whole_budget_is_still_served(
    ews: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The message that takes the answer past the budget is kept: the first item always is."""
    factory, client = ews
    attachment_id = _deliver(factory, attachment=512 * 1024)
    monkeypatch.setattr(base, "MAX_ANSWER_BYTES", 100_000)
    messages = await _owner(client).get_attachment(*[attachment_id] * 3)
    assert _outcomes(messages) == [SERVED, STOPPED, STOPPED]


async def test_the_budget_counts_bytes_not_messages(
    ews: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """30 small Error answers come to a few KB of a 150 KB budget; two ~88 KB attachments use it."""
    factory, client = ews
    attachment_id = _deliver(factory, attachment=64 * 1024)
    monkeypatch.setattr(base, "MAX_ANSWER_BYTES", 150_000)
    ids = ["bad"] * 30 + [attachment_id] * 5
    outcomes = _outcomes(await _owner(client).get_attachment(*ids))
    assert outcomes[:30] == [("Error", "ErrorInvalidAttachmentId")] * 30
    assert outcomes[30:] == [SERVED, SERVED, STOPPED, STOPPED, STOPPED]


# --------------------------------------------------------------------------- #
# GetFolder: the same cap and budget
# --------------------------------------------------------------------------- #


async def test_getfolder_at_the_cap_answers_every_id(ews: Fixture) -> None:
    _factory, client = ews
    messages = await _owner(client).get_folder(*["inbox"] * ID_CAP, shape="IdOnly")
    assert _outcomes(messages) == [SERVED] * ID_CAP


async def test_getfolder_ids_past_the_cap_each_get_a_stopped_message(ews: Fixture) -> None:
    """One answer per id, in order -- also for an id that names nothing (it is not looked up)."""
    _factory, client = ews
    ids = ["inbox"] * ID_CAP + ["inbox", "not-a-folder-id", "calendar"]
    messages = await _owner(client).get_folder(*ids, shape="IdOnly")
    assert _outcomes(messages) == [SERVED] * ID_CAP + [STOPPED] * 3
    assert messages[-1].findtext(f"{{{NS_M}}}MessageText")
    assert messages[-1].find(f"{{{NS_M}}}Folders") is not None  # as the other errors of GetFolder


async def test_a_multi_folder_getfolder_is_answered_as_separate_requests_would_be(
    ews: Fixture,
) -> None:
    """The answers of one request are the answers of the same ids asked one at a time, in order
    (a bad id fails alone with the code it always had)."""
    _factory, client = ews
    owner = _owner(client)
    ids = ["inbox", "sentitems", "calendar", "not-a-folder-id", "drafts"]
    together = await owner.get_folder(*ids)
    assert _outcomes(together) == [SERVED] * 3 + [("Error", "ErrorInvalidIdMalformed")] + [SERVED]
    for message, name in zip(together, ids, strict=True):
        (alone,) = await owner.get_folder(name)
        assert tostring(message) == tostring(alone)


async def test_getfolder_stops_serving_once_the_answer_reaches_the_budget(
    ews: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    _factory, client = ews
    monkeypatch.setattr(base, "MAX_ANSWER_BYTES", 3_000)  # a few Default-shape folders
    messages = await _owner(client).get_folder(*["inbox"] * 20)
    outcomes = _outcomes(messages)
    served = outcomes.count(SERVED)
    assert 1 < served < 20
    assert outcomes == [SERVED] * served + [STOPPED] * (20 - served)
