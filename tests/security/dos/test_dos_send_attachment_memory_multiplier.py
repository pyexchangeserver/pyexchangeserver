"""Sending an attachment used to peak at far more than its size in memory (a canary).

Attacker: any account that can send a message with an attachment (its own, ordinary use --
this is a measurement of the shared send path's cost, not a privilege escalation).

The finding (sending a large attachment from the web peaked at ~20x its size in memory): EAS
SendMail / EWS CreateItem / the web compose all routed through the same
``smtp/submission.py:submit`` -> ``_prepare_for_transmission`` / ``deliver`` / ``file_sent_copy``
pipeline, each of which held its own full-size copy of the message (parsed
``email.message.Message`` tree, re-serialized bytes, the stored blob) -- several coexisted at once.
When this test was written it read 29.1x (58.2 MiB for a 2 MiB attachment) and failed, which kept
it out of the suite (``tests/security/conftest.py``) until the send was rewritten.

It passes now, and it is in the suite. The rewrite made a
message read once and held in few copies. One EAS SendMail of a 2 MiB attachment
peaks at 8.58x the attachment in a cold process (17.2 MiB for the 2.70 MiB MIME) and at 6.44x once
a small send has warmed the process (12.9 MiB); the bound is 10x. What it measures is the whole
request: the client's own WBXML and HTTP copies, which are in the process, and the first use of
the process (imports, compiled patterns: about 4 MiB of the 17) count, and at 2 MiB they are a
large part of it. The target, at most 3x the message at 8 MiB of photos, is held per
send path by ``tests/sending/test_gates.py``.

It measures with ``tracemalloc`` over one EAS SendMail of a small (2 MiB) attachment through the
real app (``asyncio.to_thread`` worker included -- ``tracemalloc`` traces allocations
process-wide, not just on the calling thread).

Secure behaviour asserted: the peak traced memory over the send is at most ``MAX_MULTIPLIER``
times the attachment's own size.
"""

from __future__ import annotations

import gc
import os
import tracemalloc
from collections.abc import AsyncIterator
from pathlib import Path

import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.store import (
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

SENDER = "alice@example.com"
RECIPIENT = "bob@example.com"  # a local mailbox on the same server (deliver() + file_sent_copy())

#: Small enough to keep the test fast and far under the probe's memory cap. The multiplier is not
#: independent of the size any more: a part of what this measures does not grow with the
#: attachment (the first use of a process, about 4 MiB of the 17 it reads cold), so it reads higher
#: here than the stage's per-path figure at 8 MiB (``tests/sending/test_gates.py``).
ATTACHMENT_BYTES = 2 * 1024 * 1024

#: The pass mark, above what a pipeline of few copies reads here (8.58x cold and 6.44x warm: the
#: stored blob, a working copy or two, the request's own client copies and a process's first use)
#: and well below what the old pipeline read (29.1x when it was first measured, ~20x in an earlier
#: estimate). It does not move.
MAX_MULTIPLIER = 10.0

Fixture = tuple[sessionmaker[Session], TestClient]


@pytest_asyncio.fixture
async def eas(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'eas.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, SENDER, "pw")
        create_user(session, RECIPIENT, "pw")
    client = TestClient(TestServer(build_eas_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()
        engine.dispose()


def _mime_with_attachment(attachment_bytes: int) -> bytes:
    from email.message import EmailMessage

    message = EmailMessage()
    message["From"] = SENDER
    message["To"] = RECIPIENT
    message["Subject"] = "one attachment"
    message.set_content("see attached")
    message.add_attachment(
        os.urandom(attachment_bytes),
        maintype="application",
        subtype="octet-stream",
        filename="blob.bin",
    )
    return message.as_bytes()


async def test_dos4_sending_an_attachment_does_not_peak_at_many_times_its_size(
    eas: Fixture,
) -> None:
    """One EAS SendMail of a 2 MiB attachment; the peak must stay under 10x its size."""
    _factory, client = eas
    mime = _mime_with_attachment(ATTACHMENT_BYTES)
    eas_client = EasClient(client, username=SENDER, password="pw")

    gc.collect()
    tracemalloc.start()
    tracemalloc.reset_peak()
    base = tracemalloc.get_traced_memory()[0]
    await eas_client.send_mail(mime, client_id="dos4-probe")
    _current, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    delta = peak - base
    multiplier = delta / ATTACHMENT_BYTES
    assert multiplier <= MAX_MULTIPLIER, (
        f"sending ONE {ATTACHMENT_BYTES / 1024 / 1024:.0f} MiB attachment (EAS SendMail, a MIME "
        f"of {len(mime) / 1024 / 1024:.1f} MiB) peaked at {delta / 1024 / 1024:.1f} MiB traced "
        f"allocation -- {multiplier:.1f}x the attachment's own size (bound {MAX_MULTIPLIER:.0f}x); "
        "the shared compose/sign/queue path holds several full copies at once"
    )
