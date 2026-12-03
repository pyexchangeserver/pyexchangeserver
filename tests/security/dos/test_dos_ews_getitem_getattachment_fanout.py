"""EWS GetItem / GetAttachment have no per-request id cap.

Attacker: any account with valid credentials for its OWN mailbox, holding (or able to receive)
one item with an attachment -- the smallest, most innocuous mail will do.

``requested_attachment_ids`` / ``requested_item_ids`` (``ews/operations/base.py``) return every
``t:AttachmentId`` / ``t:ItemId`` a request's ``m:AttachmentIds`` / ``m:ItemIds`` names, with no
count bound; nothing above them bounds it either (the 64 MiB body cap is irrelevant -- one id is
~60-150 bytes, so millions fit). ``handle_get_attachment`` (``ews/operations/getattachment.py``)
and ``handle_get_item`` (``ews/operations/getitem.py``, with ``IncludeMimeContent``) loop over
every id and base64-emit the FULL stored content for each -- the same id may be repeated, so one
small stored attachment or message is enough to drive the response to any size the attacker
likes. The whole response is built as a list of strings and joined (``operation_response``)
before a byte is sent.

Exploit (kept small -- well under the 1 GB probe cap): deliver ONE small (128 KiB) attachment /
message to the attacker's own mailbox, then name its id ``ATTACK_IDS`` times (a modest few
hundred) in one ``GetAttachment`` / ``GetItem`` request. A real Mac or iPhone never asks for more
than a handful of ids at once.

Secure behaviour asserted: a request naming more ids than ``SANE_ID_CAP`` (a few hundred -- the
reviewer's own suggested bound, comfortably above anything a real client sends) does not come
back with more than ``SANE_ID_CAP`` successfully-served entries -- the excess is refused (a
server batch-limit error, ``ErrorBatchProcessingStopped`` or similar) rather than built and sent.
"""

from __future__ import annotations

import base64
import os
from collections.abc import AsyncIterator
from email.message import EmailMessage
from pathlib import Path

import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.delivery import deliver
from pyexchangeserver.ews.attachments import encode_attachment_id
from pyexchangeserver.ews.items import encode_item_id
from pyexchangeserver.ews.soap import build_request_envelope
from pyexchangeserver.ews.transport import EWS_PATH, build_ews_app
from pyexchangeserver.store import (
    Attachment,
    Mailbox,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

ATTACKER = "mallory@example.com"

#: One small stored attachment/body -- far smaller than the 25 MiB a real client might send.
STORED_BYTES = 128 * 1024
#: Repetitions of that ONE id in a single request: a modest few hundred, not the millions that
#: would fit the 64 MiB body cap.
ATTACK_IDS = 3000
#: A generous per-request id cap a fix might choose (the reviewer's own "a few hundred is ample").
SANE_ID_CAP = 1000

Fixture = tuple[sessionmaker[Session], TestClient]


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'ews.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ATTACKER, "pw")
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()
        engine.dispose()


def _auth() -> dict[str, str]:
    token = base64.b64encode(f"{ATTACKER}:pw".encode()).decode("ascii")
    return {"Authorization": f"Basic {token}", "Content-Type": "text/xml"}


def _deliver_with_attachment(factory: sessionmaker[Session]) -> str:
    """One message with a 128 KiB attachment, in the attacker's own mailbox; its AttachmentId."""
    message = EmailMessage()
    message["From"] = ATTACKER
    message["To"] = ATTACKER
    message["Subject"] = "one small attachment"
    message.set_content("see attached")
    message.add_attachment(
        os.urandom(STORED_BYTES),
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
        return encode_attachment_id(mailbox.id, item.mid, attachment.attach_number)


def _deliver_with_body(factory: sessionmaker[Session]) -> str:
    """One message with a 128 KiB body, in the attacker's own mailbox; its ItemId."""
    message = EmailMessage()
    message["From"] = ATTACKER
    message["To"] = ATTACKER
    message["Subject"] = "one message with a big body"
    message.set_content(os.urandom(STORED_BYTES).hex())
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        item = deliver(session, mailbox, message.as_bytes())
        return encode_item_id(mailbox.id, item.mid)


async def test_dos5_getattachment_does_not_serve_more_than_a_sane_number_of_ids(
    ews: Fixture,
) -> None:
    """One request names ONE small attachment's id 3000 times; at most 1000 may be served."""
    factory, client = ews
    attachment_id = _deliver_with_attachment(factory)
    ids_xml = "".join(f'<t:AttachmentId Id="{attachment_id}"/>' for _ in range(ATTACK_IDS))
    body_xml = f"<m:GetAttachment><m:AttachmentIds>{ids_xml}</m:AttachmentIds></m:GetAttachment>"
    response = await client.post(
        EWS_PATH, data=build_request_envelope(body_xml).encode("utf-8"), headers=_auth()
    )
    body = await response.read()
    successes = body.count(b'ResponseClass="Success"')

    assert successes <= SANE_ID_CAP, (
        f"a GetAttachment naming ONE {STORED_BYTES // 1024} KiB attachment's id {ATTACK_IDS} "
        f"times got {successes} full base64 copies back (a sane per-request cap is "
        f"{SANE_ID_CAP}); the response was {len(body) / 1024 / 1024:.1f} MiB (status "
        f"{response.status}) for a request a real Mac or iPhone never sends"
    )


async def test_dos5_getitem_include_mime_content_does_not_serve_more_than_a_sane_number_of_ids(
    ews: Fixture,
) -> None:
    """ONE message's id 3000 times with IncludeMimeContent in one request: 1000 served at most."""
    factory, client = ews
    item_id = _deliver_with_body(factory)
    ids_xml = "".join(f'<t:ItemId Id="{item_id}"/>' for _ in range(ATTACK_IDS))
    body_xml = (
        "<m:GetItem><m:ItemShape><t:BaseShape>IdOnly</t:BaseShape>"
        "<t:IncludeMimeContent>true</t:IncludeMimeContent></m:ItemShape>"
        f"<m:ItemIds>{ids_xml}</m:ItemIds></m:GetItem>"
    )
    response = await client.post(
        EWS_PATH, data=build_request_envelope(body_xml).encode("utf-8"), headers=_auth()
    )
    body = await response.read()
    successes = body.count(b'ResponseClass="Success"')

    assert successes <= SANE_ID_CAP, (
        f"a GetItem (IncludeMimeContent) naming ONE {STORED_BYTES // 1024} KiB message's id "
        f"{ATTACK_IDS} times got {successes} full MIME copies back (a sane per-request cap is "
        f"{SANE_ID_CAP}); the response was {len(body) / 1024 / 1024:.1f} MiB (status "
        f"{response.status}) for a request a real Mac or iPhone never sends"
    )
