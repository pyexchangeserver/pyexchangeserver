"""A rollback past the held-item record and a roll-forward must not leave the record
trusted when it is stale (audit-proto-01).

docs/operations.md says a rollback with a newer database is harmless because migrations are
additive and the older code ignores the new column or table. For the held-item record that is true
of the schema but not of the DATA: the release before S1 (``932f3ce~1``) keeps minting SyncKeys for
a collection whose ``held_tracked`` is set, without writing ``sync_held``. When this code runs
again the device presents the current SyncKey; the record, which misses everything delivered
meanwhile, must be recognised as of another generation (``SyncState.held_key``) and re-seeded.

This runs the REAL pre-S1 code (``git archive`` of that commit into ``tmp_path``, imported in a
subprocess) for the Sync that happens "during the rollback", on one scratch SQLite file; it is
skipped where the git history is not available. ``tests/eas/test_eas_held_items.py`` has the same
scenario in-process.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from email.message import EmailMessage
from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select

from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.store import (
    Folder,
    Item,
    Mailbox,
    create_db_engine,
    create_session_factory,
    create_user,
    delete_item,
    init_schema,
    session_scope,
)

REPO = Path(__file__).resolve().parents[2]
PRE_S1 = "932f3ce~1"


OLD_SYNC = textwrap.dedent(
    """
    import asyncio, sys
    import pyexchangeserver
    from aiohttp.test_utils import TestClient, TestServer
    from pyexchangeserver.eas.client import EasClient
    from pyexchangeserver.eas.transport import build_eas_app
    from pyexchangeserver.store import create_db_engine, create_session_factory

    async def main(db, fid, key):
        assert pyexchangeserver.__file__.startswith(sys.argv[4]), pyexchangeserver.__file__
        factory = create_session_factory(create_db_engine(f"sqlite+pysqlite:///{db}"))
        client = TestClient(TestServer(build_eas_app(factory)))
        await client.start_server()
        try:
            eas = EasClient(client, username="alice@example.com", password="pw")
            coll = await eas.sync(fid, key, body_type=1)
            adds = []
            cmds = coll.find("Commands")
            if cmds is not None:
                adds = [c.find("ServerId").text for c in cmds.children if c.tag == "Add"]
            print(coll.find("SyncKey").text, ",".join(adds))
        finally:
            await client.close()

    asyncio.run(main(sys.argv[1], sys.argv[2], sys.argv[3]))
    """
)


def _sync_key(collection: Element) -> str:
    node = collection.find("SyncKey")
    assert node is not None and node.text is not None
    return node.text


def _mail(factory, subject: str) -> str:  # noqa: ANN001
    msg = EmailMessage()
    msg["From"] = "bob@example.net"
    msg["To"] = "alice@example.com"
    msg["Subject"] = subject
    msg.set_content("body")
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        deliver(session, mailbox, msg.as_bytes())
        item = session.scalar(select(Item).where(Item.subject == subject))
        assert item is not None
        return str(item.mid)


def _ids(collection, tag: str) -> list[str]:  # noqa: ANN001
    cmds = collection.find("Commands") if collection is not None else None
    if cmds is None:
        return []
    return [c.find("ServerId").text for c in cmds.children if c.tag == tag]


async def test_rollback_past_s1_then_forward_still_sends_the_delete(tmp_path: Path) -> None:
    old_root = tmp_path / "pre_s1"
    old_root.mkdir()
    archive = subprocess.run(
        ["git", "-C", str(REPO), "archive", PRE_S1, "src"], capture_output=True, check=False
    )
    if archive.returncode != 0:
        pytest.skip("the pre-S1 commit is not in this checkout's git history")
    subprocess.run(["tar", "-x", "-C", str(old_root)], input=archive.stdout, check=True)

    db = tmp_path / "live.db"
    engine = create_db_engine(f"sqlite+pysqlite:///{db}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw")
        fid = str(session.scalar(select(Folder.fid).where(Folder.special_role == "inbox")))
    assert fid != "None"

    # 1. this code: the iPhone syncs the Inbox; the held set is tracked from here
    _mail(factory, "first")
    client = TestClient(TestServer(build_eas_app(factory)))
    await client.start_server()
    try:
        eas = EasClient(client, username="alice@example.com", password="pw")
        key = _sync_key(await eas.sync(fid, "0"))
        key = _sync_key(await eas.sync(fid, key, body_type=1))
    finally:
        await client.close()

    # 2. pyx-rollback to pre-S1 code; a message arrives and the iPhone syncs it (old code)
    x = _mail(factory, "arrived during the rollback")
    env = {**os.environ, "PYTHONPATH": str(old_root / "src")}
    done = subprocess.run(
        [sys.executable, "-c", OLD_SYNC, str(db), fid, key, str(old_root / "src")],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )
    assert done.returncode == 0, done.stderr[-3000:]
    key, adds = done.stdout.split()[0], done.stdout.split()[1].split(",")
    assert adds == [x]  # the iPhone now HAS message x

    # 3. pyx-deploy this code again; the message is deleted on the server (EWS / web / rule)
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == int(x)))
        assert item is not None
        delete_item(session, item)
    client = TestClient(TestServer(build_eas_app(factory)))
    await client.start_server()
    try:
        eas = EasClient(client, username="alice@example.com", password="pw")
        after = await eas.sync(fid, key, body_type=1)
    finally:
        await client.close()
    engine.dispose()
    # the iPhone holds x (added by the pre-S1 code during the rollback): it must be told to drop it
    assert _ids(after, "Delete") == [x]
