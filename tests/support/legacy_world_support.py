"""A database written by the code before it, and what is made of it.

``tests/fixtures/legacy_world.sqlite`` (not ``.db``: ``.gitignore`` keeps those out) was written by
**9fbbb8b**, the last commit before the accessor
(``git archive 9fbbb8b``, :func:`build_world` run on it in the world of ``sc.scenario_world``):
every message in the old column (``item.mime_blob``), every file in ``attachment.content``, the
queued sends in ``outbound_message.mime_blob``, the columns of the blob store NULL. It is Alice's
world: eleven messages in her Inbox (the shapes of ``shared_store_scenarios``: a note, a threaded
note, nine photos, HTML with inline images, a winmail.dat, a signed message, a header only, an
empty one, one with no blank line, a body of 256 KiB and a header block of 256 KiB and one byte),
two drafts, and the Sent
Items and the queue of two sends by EAS SendMail. Its rows are what 9fbbb8b wrote, every one; the
blob table (empty), its index and its triggers are brought to the M1 of the tree by a step of the
recorder (``--refresh-blob-schema``), because M1 changed after 9fbbb8b and before it
ever ran on a live database.

The digests in ``test_legacy_world.py`` (``WORLD``, ``WORLD_WIRE``,
``OPERATION_DIGESTS``) were taken by the same code run on the same file: **by 9fbbb8b**. This module
is what both ran: :func:`digests` (what the rows hold, what EWS, EAS and the web serve of every
message, what the relay sends and leaves in the queue) and :func:`operate` (an EWS CopyItem, a flag
and a read mark, a MoveItem, a DeleteItem, a SendItem, each on a private copy of the file). It names
nothing the shared store adds, so it runs on either tree: ``tests/support/record_legacy_world.py``
(``PYTHONPATH=<tree>/src:<tree>/tests``) is how the file was made and the figures were taken, and
how to take them again.
"""

from __future__ import annotations

import random
import shutil
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import sqlalchemy as sa
from alembic.config import Config as AlembicConfig
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory

import one_reading_scenarios as sc
import served_bytes
import shared_store_scenarios as s2b
from pyexchangeserver.ews.items import encode_item_id
from pyexchangeserver.smtp import srs, submission
from pyexchangeserver.store import (
    SpecialFolder,
    create_db_engine,
    create_read_only_engine,
    create_read_session_factory,
    create_session_factory,
)

#: The messages of Alice's Inbox, in the order they were stored (shapes of
#: ``shared_store_scenarios``).
INBOX = (
    "a plain note",
    "a threaded note",
    "nine photos",
    "html with inline images",
    "a winmail.dat",
    "a signed message",
    "header only",
    "empty",
    "no blank line, no final CRLF",
    "a body of 256 KiB",
    "a header block of 256 KiB and one",
)
#: Her Drafts, and the messages she sent with EAS SendMail.
DRAFTS = ("a plain note", "nine photos")
SENT = ("a plain note", "html with inline images")

#: Where the file is.
FIXTURE = Path(__file__).parents[1] / "fixtures" / "legacy_world.sqlite"


async def build_world(env: sc.Env) -> None:
    """The recipe of the file (run on 9fbbb8b, in ``sc.scenario_world``): the Inbox, the Drafts,
    and two sends by EAS SendMail with a copy in Sent Items."""
    for shape in INBOX:
        sc.store(env, s2b.SHAPES[shape](), SpecialFolder.INBOX)
    for shape in DRAFTS:
        sc.store(env, s2b.SHAPES[shape](), SpecialFolder.DRAFTS)
    client = await sc.with_servers(env)
    phone = s2b.eas_as(env, sc.ALICE)
    for number, shape in enumerate(SENT):
        await phone.send_mail(s2b.SHAPES[shape](), client_id=f"world-{number}", save_to_sent=True)
    await client.close()
    env.client = None


def pin(patch: pytest.MonkeyPatch) -> None:
    """What ``sc.scenario_world`` pins, for a world it did not make: the boundary of a multipart,
    the Message-ID and Date the server mints, the moment of an SRS address."""
    patch.setattr(random, "randrange", lambda _n: 123456789)
    patch.setattr(submission, "make_msgid", lambda domain=None: f"<minted@{domain}>")
    patch.setattr(submission, "format_datetime", lambda _moment: "Thu, 15 Oct 2026 08:00:00 +0000")
    patch.setattr(srs, "time", SimpleNamespace(time=lambda: sc.SRS_NOW))


@asynccontextmanager
async def opened(copy: Path, patch: pytest.MonkeyPatch) -> AsyncIterator[sc.Env]:
    """The database at ``copy`` as an ``Env`` (a writing engine and a read-only one) with the
    stamps pinned; its servers are closed, and its engines, at the end of the block."""
    pin(patch)
    url = f"sqlite+pysqlite:///{copy}"
    engine = create_db_engine(url)
    read_engine = create_read_only_engine(url)
    env = sc.Env(create_session_factory(engine), create_read_session_factory(read_engine), None, [])
    try:
        yield env
    finally:
        if env.client is not None:
            await env.client.close()
        read_engine.dispose()
        engine.dispose()


#: The revision the schema of the file is at: it was written by 9fbbb8b, which has M1 (the blob
#: store) and nothing after it.
FIXTURE_REVISION = "2cff3f343a9d"


def migrated(database: Path) -> None:
    """Bring the file at ``database`` to the schema this tree expects, as ``pyx-deploy`` brings the
    previous release's database before the new release opens it: the revisions that follow
    :data:`FIXTURE_REVISION`, in order, each one's ``upgrade()`` run on the file itself (not
    ``alembic upgrade``, which wants an ``alembic_version`` that a file written by ``create_all``
    does not have). A column the file lacks (a nullable one a later item added) is added here, and
    the file need not be written again at each. A tree with no revision after the file's, the code
    before them, which the recorder runs this on, leaves it as it is.

    The revision reached is stamped on the file (``alembic_version``), as ``alembic upgrade`` stamps
    it, and a file that has one starts from it: a copy of a copy is migrated once, not twice."""
    config = AlembicConfig()
    config.set_main_option(
        "script_location", str(Path(__file__).resolve().parents[2] / "migrations")
    )
    script = ScriptDirectory.from_config(config)
    engine = sa.create_engine(f"sqlite+pysqlite:///{database}")
    try:
        with engine.begin() as connection:
            context = MigrationContext.configure(connection)
            current = context.get_current_revision() or FIXTURE_REVISION
            pending = list(script.iterate_revisions("heads", current))  # (newest first)
            with Operations.context(context):
                for revision in reversed(pending):
                    revision.module.upgrade()
            if pending:
                context.stamp(script, "heads")
    finally:
        engine.dispose()


def copy_of(fixture: Path, directory: Path, name: str = "world.db") -> Path:
    """A private copy of the file to work on, brought to the schema of this tree (:func:`migrated`;
    it was checkpointed: a database and no log), as private as the server keeps its own."""
    target = directory / name
    shutil.copyfile(fixture, target)
    target.chmod(0o600)
    migrated(target)
    return target


async def digests(env: sc.Env, *, wire: bool = False) -> dict[str, str]:
    """What the database holds and serves, as the three digests of ``GOLDEN2B`` (eight hex digits
    each): ``rows`` (every message, file and queued row), ``served`` (what EWS, EAS and the web
    serve of every mail item) and, with ``wire``, ``wire`` (what the relay sends to a local peer,
    DKIM verified, and what it leaves in the queue: it settles the queue, so it comes last)."""
    result: dict[str, Any] = s2b.stable_queue(sc.dump_world(env.factory), env)
    result["served"] = await served_bytes.dump_served(env.factory, env.read_factory)
    if wire:
        result["wire"] = await served_bytes.relay_wire(env.factory, env.read_factory)
        result["queue_after"] = s2b.queue_after_the_relay(env)
    return {
        part: served_bytes.digest({k: result[k] for k in keys if k in result})[:8]
        for part, keys in s2b.PARTS.items()
        if any(k in result for k in keys)
    }


def reference(env: sc.Env, shape: str, role: SpecialFolder = SpecialFolder.INBOX) -> str:
    """The EWS ItemId of Alice's message of this ``shape``, in the order it was stored."""
    order = INBOX if role is SpecialFolder.INBOX else DRAFTS
    item = s2b.items_of(env, sc.ALICE, role)[order.index(shape)]
    return encode_item_id(item.mailbox_id, item.mid)


async def operate(name: str, env: sc.Env) -> dict[str, str]:
    """One operation on the world, by EWS as Alice, and the digests after it (with what the relay
    sends for the one that sends)."""
    await sc.with_servers(env)
    ews = s2b.ews_as(env, sc.ALICE)
    if name == "copy":
        await ews.copy_item(reference(env, "nine photos"), to_folder="drafts")
    elif name == "flag":
        item = s2b.items_of(env, sc.ALICE, SpecialFolder.INBOX)[INBOX.index("a body of 256 KiB")]
        for directive in (s2b.FLAGGED, s2b.MARKED_READ):
            await ews.call(s2b.update_item_xml(item, directive))
    elif name == "move":
        await ews.move_item(
            reference(env, "a header block of 256 KiB and one"), to_folder="sentitems"
        )
    elif name == "delete":
        await ews.delete_item(reference(env, "a winmail.dat"), delete_type="HardDelete")
    elif name == "senditem":
        await ews.send_item(reference(env, "nine photos", SpecialFolder.DRAFTS), save_to_sent=True)
    else:
        raise ValueError(name)
    return await digests(env, wire=name == "senditem")


OPERATIONS = ("copy", "flag", "move", "delete", "senditem")
