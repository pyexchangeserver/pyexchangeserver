"""The last send paths over 3 x the message.

After the one reading, four paths still peaked above the target of 3 x at 8 MiB
of photos (``tracemalloc``, the request built before the count starts): a SmartReply
(3.79 x), an EWS SendItem of a draft edited since it was stored (3.78 x) and the web's Send of
one (3.54 x of the message the harness names, 4.6 x of the message it sends), and the
inbound delivery of a winmail.dat (3.90 x). Counted as the gates count a peak,
``tracemalloc``'s plus SQLite's high-water growth over the send, and against the largest
message the send stored, they were 3.82, 3.78, 4.60 and 3.93; the web's Send of a draft it
relays was 3.06, and a SmartForward held 3.93 x at the statement that marks its source
answered (Python's copies of the message and SQLite's rebuild of the source's row, together).

* **A SmartReply** threaded its message in a copy of its own (In-Reply-To and References, written
  last in the header block) and made the wire message in another: the client's MIME, the threaded
  copy, the wire copy and the reading. The threading fields go into the wire message's own header
  edit now (``prepare_submission(thread=...)``, ``headeredit.edit_headers_in_one_copy``): the second
  edit is made on the header block of the first one's result, and the body is copied once. Where
  that cannot be shown to give the bytes of the two edits (the identity gate rewrites a From, an
  attachment merge follows, the line ends are not CRLF, a field holds an encoded word, either edit
  would parse the whole message the old way or raises) the two are made one after the other.
* **A draft edited since it was stored** is composed from its rows: the stored MIME, the files,
  the message composed with the policy's LF line ends and the CRLF copy ``prepare_send`` made of it
  were four copies at the peak. The message is written with CRLF line ends where it is composed
  (``AttachedFiles.as_bytes(crlf=True)``, ``compose_crlf_from_store``: the bytes of
  ``crlf_endings`` of the one ``compose_from_store`` composes, whose signature is as it was), the
  stored MIME is read as its header block
  alone (what a composed message reads of it), and the files are let go of once they are in the
  message (``outgoing.let_go_of_bodies``, called by ``prepare_send``'s ``spend`` hook; the web's
  Send of a draft it rewrites lets go of the stored MIME the same way, and hands its message to the
  finalizer in a list that the finalizer empties).
* **A winmail.dat** was expanded whole (``expand_mime``: three copies of the message) only to
  record the length of the expansion. ``tnefmime.expanded_size`` adds the lengths of the plan up
  (a file's part from its size) and copies nothing.

These tests pin, with the lock probe's SQLite reading (``write_lock_probe``):

* the peaks, each at most 3 x its message at 8 MiB of photos, against the largest message the send
  stored (the web's against the message it sends, not the 4/3 more the harness's ``Send.message``
  names): a SmartReply, an EWS SendItem of an edited draft, the web's Send of a draft it relays and
  of one it rewrites, a winmail.dat delivered; and a SmartForward, and a SmartReply to a large
  message, at the statement that marks the source answered (SQLite rebuilds the source's row
  there, 2 x its MIME: Python's copies of the message are gone by then, at most 0.5 x the message
  alive where a forward held 1.79 x), and the forward at the most it holds at once, per statement;
* the bytes: ``edit_headers`` is the old ``edit_headers`` and the one-copy edit the two edits
  one after the other, on the corpus of the header-block tests; the wire message of a reply, its
  envelope and its Bcc rows are those of the threaded message, for every shape of the corpus
  and every decision the identity gate and the merge make; ``compose_crlf_from_store`` is
  ``crlf_endings`` of the old composer's message, on a corpus of drafts (text and HTML bodies,
  every line break in the body, inline images, files of every size around the base64 line and
  the composer's piece, a Bcc, an alias From, a previous MIME);
  ``expanded_size`` is ``len(expand_mime(...))`` of the old ``expand_mime``, which
  ``expand_mime`` still is, byte for byte, on a corpus of TNEF plans;
* what rows and wire bytes a client and a recipient see: the digests of ``one_reading_scenarios``'s
  second matrix, recorded on the code before this change (``PYX_GOLDEN_DIR``, see ``GOLDEN18``).

The equivalence tests that compared with a verbatim copy of the old code were retired: the
header edit is pinned by the header-block tests,
the two-edit tests compose the live ``edit_headers`` / ``_thread_from_source`` /
``_edit_for_transmission``, and the composer's and ``expand_mime``'s output is held to digests
recorded from the old code's proven-equal output. Names this change adds are used where they are
needed (never at import).
"""

from __future__ import annotations

import binascii
import gc
import hashlib
import io
import json
import os
import random
import re
import tracemalloc
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence
from dataclasses import dataclass, replace
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import func, select

import one_reading_scenarios as sc
import tnef_builder as tb
from mail.test_tnef_mime import (
    FILES as TNEF_FILES,
)
from mail.test_tnef_mime import (
    PDF,
    TEXT,
    TNEF_PAYLOAD,
    TNEF_SIZE,
    _outlook,
    _wrap,
)
from pyexchangeserver import compose, delivery, outgoing, sendidentity
from pyexchangeserver.content import headeredit, tnefmime
from pyexchangeserver.content.headeredit import crlf_endings
from pyexchangeserver.content.headerguard import DEFAULT_POLICY, SMTP_POLICY, parse_bytes
from pyexchangeserver.content.mime import defang_headers, header_section, straighten_headers
from pyexchangeserver.content.reading import MessageReading
from pyexchangeserver.content.tnefmime import BodyPlan, FileSpec, PartPlan
from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.commands import sendmail
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.ews.transport import add_ews_routes
from pyexchangeserver.sendidentity import CallerIdentity
from pyexchangeserver.smtp import submission
from pyexchangeserver.store import (
    Item,
    OutboundMessage,
    RecipientType,
    SpecialFolder,
    session_scope,
)
from pyexchangeserver.web.apps.mail import drafts
from sending.test_header_block import (
    CORPUS,
    REMOVE_BCC,
    STAMPS,
    fixed_clock,  # noqa: F401  (a fixture: the stamps a send mints, pinned)
    outcome,
)
from sending.test_one_reading import (
    _PW_HASH,
    ALICE,
    BOB,
    DAN,
    HTTP_PATHS,
    PATHS,
    Rig,
    Send,
    World,
    _compose_request,
    _eas_post,
    inbound_message,
    mailbox_of,
    make_ews_senditem,
    make_web_send,
    make_world,
    photos_message,
    smartforward_source,
)
from sending.test_parse_layer import traced_peak
from write_lock_probe import lock_probe, sqlite_memory_available

MIB = 1 << 20
CRLF = b"\r\n"

#: What a send may hold at its peak, in multiples of its message (the target).
BOUND = 3.0


@pytest.fixture(autouse=True)
def _cheap_passwords(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "pyexchangeserver.store.provisioning.hash_password", lambda _password: _PW_HASH
    )


@pytest_asyncio.fixture
async def rig_for(tmp_path: Path) -> AsyncIterator[Callable[[str, int], Awaitable[Rig]]]:
    """``await rig_for(path, mib)``: the world of that path (EAS and EWS served for the paths that
    are requests to them), disposed at the end."""
    made: list[tuple[World, TestClient | None]] = []

    async def build(path: str, mib: int) -> Rig:
        folder = tmp_path / f"w{len(made)}"
        folder.mkdir()
        world = make_world(folder)
        client = None
        if path in HTTP_PATHS:
            app = build_eas_app(world.factory, read_factory=world.read_factory)
            add_ews_routes(app, world.factory, read_factory=world.read_factory)
            client = TestClient(TestServer(app))
            await client.start_server()
        made.append((world, client))
        return Rig(world, client, mib)

    yield build
    for world, client in made:
        if client is not None:
            await client.close()
        world.read_engine.dispose()
        world.engine.dispose()


# --------------------------------------------------------------------------- #
# The peak, as the gates count it
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Peak:
    """What a send held at most: ``tracemalloc``'s peak above its start (every thread), and how far
    SQLite's own memory (``sqlite3_memory_highwater``: page caches, statements, the copies of the
    values it is handed to bind, which ``tracemalloc`` cannot see) went above its start."""

    traced: int
    sqlite: int

    @property
    def total(self) -> int:
        return self.traced + self.sqlite

    def says(self, message: int) -> str:
        return (
            f"{self.total / message:.2f} x the message of {message / MIB:.2f} MiB "
            f"(Python {self.traced / message:.2f} x, SQLite {self.sqlite / message:.2f} x; "
            f"the bound is {BOUND:.1f} x)"
        )


async def peak_of(run: Callable[[], Awaitable[None]]) -> Peak:
    """The peak of ``run()``: the request, or the stored rows the send reads, are built before
    this starts counting."""
    gc.collect()
    tracemalloc.start(1)
    try:
        base = tracemalloc.get_traced_memory()[0]
        tracemalloc.reset_peak()
        with lock_probe() as probe:
            await run()
        traced = tracemalloc.get_traced_memory()[1] - base
    finally:
        tracemalloc.stop()
    memory = probe.sqlite_memory()
    assert memory is not None, "SQLite's memory cannot be read here"
    return Peak(traced, memory.growth)


def stored_message(world: World) -> int:
    """The largest message the send stored: after it, in the world, the length (the row's
    ``mime_len``, as SQL has it) of the longest MIME of an item or of a queued message.
    ``Send.message`` of the one-reading makers is not that for the web's Send (its draft holds
    6 MiB of files, which are 8 MiB as base64, and it names 10.67 MiB) or for a SmartForward
    (10.67 MiB, the message is 10.95)."""
    with session_scope(world.factory) as session:
        items = session.scalar(select(func.max(Item.mime_blob.size_sql()))) or 0
        queued = session.scalar(select(func.max(OutboundMessage.mime_blob.size_sql()))) or 0
    return max(items, queued)


@dataclass(frozen=True)
class AtOnce:
    """What a send held at once, SQL statement by SQL statement: the most Python memory alive
    between two statements (``python``), and at every statement the Python memory alive plus how far
    SQLite's memory went above where the statement found it (``together``, and the statement)."""

    python: int
    together: int
    statement: str

    @property
    def total(self) -> int:
        return max(self.python, self.together)


async def at_once_of(run: Callable[[], Awaitable[None]]) -> AtOnce:
    """The :class:`AtOnce` of ``run()``, the request built before the count starts."""
    from sqlalchemy import event
    from sqlalchemy.engine import Engine

    from write_lock_probe import _sqlite_counters

    counters = _sqlite_counters()
    assert counters is not None, "SQLite's memory cannot be read here"
    seen: list[list[Any]] = []
    gc.collect()
    tracemalloc.start(1)
    base = tracemalloc.get_traced_memory()[0]
    tracemalloc.reset_peak()

    def before(conn: Any, cursor: Any, statement: str, *rest: Any) -> None:
        seen.append([tracemalloc.get_traced_memory()[0] - base, statement, counters.used()])
        counters.highwater(reset=True)

    def after(conn: Any, cursor: Any, statement: str, *rest: Any) -> None:
        if seen and len(seen[-1]) == 3:
            seen[-1].append(max(counters.highwater(reset=True) - seen[-1][2], 0))

    event.listen(Engine, "before_cursor_execute", before)
    event.listen(Engine, "after_cursor_execute", after)
    try:
        await run()
        python = tracemalloc.get_traced_memory()[1] - base
    finally:
        event.remove(Engine, "before_cursor_execute", before)
        event.remove(Engine, "after_cursor_execute", after)
        tracemalloc.stop()
    together, statement = max(
        ((live + growth, text) for live, text, _used, growth in (r for r in seen if len(r) == 4)),
        default=(0, ""),
    )
    return AtOnce(python, together, statement[:80])


#: ``PYX_PEAK_TABLE=<file>`` appends a JSON line for every peak the tests below measure: the path,
#: the peak and the message. The table of the report is made from it.
TABLE = os.environ.get("PYX_PEAK_TABLE")


def record(name: str, peak: Peak, message: int) -> None:
    if TABLE:
        row = {"path": name, "traced": peak.traced, "sqlite": peak.sqlite, "message": message}
        with open(TABLE, "a", encoding="utf-8") as out:
            out.write(json.dumps(row) + "\n")


needs_sqlite_memory = pytest.mark.skipif(
    not sqlite_memory_available(), reason="SQLite's memory cannot be read here"
)
big_body = pytest.mark.filterwarnings("ignore:Sending a large body:ResourceWarning")


@needs_sqlite_memory
@big_body
@pytest.mark.parametrize(
    "path",
    ["eas_smartreply", "ews_senditem_edited", "inbound_winmail", "web_send", "web_send_edited"],
)
async def test_a_send_peaks_at_most_three_times_its_message(
    path: str, rig_for: Callable[[str, int], Awaitable[Rig]]
) -> None:
    """At 8 MiB of photos, ``tracemalloc``'s peak and SQLite's high-water growth over the send, in
    multiples of the largest message the send stored (:func:`stored_message`):

    * a SmartReply, 3.82 x before (the client's MIME, the threaded copy, the wire copy and the
      reading);
    * an EWS SendItem of a draft edited since it was stored, 3.78 x (the stored MIME, the files,
      the message composed with LF line ends and its CRLF copy);
    * the web's Send of one, 4.60 x (the same, and the wire message and the decoded files of its
      reading), and of one that was not edited, 3.06 x (the stored MIME, the wire message written
      from its skeleton, and the decoded photos);
    * the inbound delivery of a message with a winmail.dat, 3.93 x (the expanded MIME built whole to
      record its length).

    The request, or the stored rows the send reads, are built before the count starts."""
    maker, _ = PATHS[path]
    rig = await rig_for(path, 8)
    send = await maker(rig)
    peak = await peak_of(send.run)
    message = stored_message(rig.world)
    record(path, peak, message)
    assert peak.total <= BOUND * message, peak.says(message)


@needs_sqlite_memory
@big_body
async def test_a_forward_never_holds_more_than_three_times_its_message_at_once(
    rig_for: Callable[[str, int], Awaitable[Rig]],
) -> None:
    """A SmartForward of a source with 8 MiB of photos: Python holds 2.05 x the message at the
    compose (the merged message and the wire copy) and SQLite 2.04 x at one statement, the UPDATE
    that marks the source answered, which rebuilds the source's row and its MIME in SQLite's memory
    (twice that row's MIME: the schema's, and the blob store's). Their sum (4.16 x) is two
    peaks that are not at one moment; what is held at once, statement by statement, is the
    bound: before this change the wire copy and the reading's photos were still alive at the
    UPDATE (4.1 x)."""
    rig = await rig_for("eas_smartforward", 8)
    send = await PATHS["eas_smartforward"][0](rig)
    held = await at_once_of(send.run)
    message = stored_message(rig.world)
    assert held.total <= BOUND * message, (
        f"{held.total / message:.2f} x the message of {message / MIB:.2f} MiB at once: Python "
        f"{held.python / message:.2f} x between statements, {held.together / message:.2f} x at "
        f"{held.statement!r}"
    )


# --------------------------------------------------------------------------- #
# What a client and a recipient see: the digests of the scenarios, recorded before this change
# --------------------------------------------------------------------------- #

#: ``PYX_GOLDEN_DIR=<dir>`` records instead of asserting: each scenario's dump is written to
#: ``<dir>/<path>--<shape>.json`` and its digest appended to ``<dir>/golden.txt``. Run on the code
#: before this change (``git archive HEAD`` of the commit it is made on, db8affc), it is how
#: ``GOLDEN18`` below was made; run on any version, it gives the dumps to compare when a digest
#: differs.
GOLDEN_DIR = os.environ.get("PYX_GOLDEN_DIR")

#: (path, shape) -> the digest of the dump of the code before this change (db8affc). The reply to a
#: source whose Message-ID holds what looks like an encoded word was recorded again on 2026-12-30:
#: its In-Reply-To and References are that id to the letter, where the word in it was decoded. Those
#: of ``ews_senditem_edited`` were recorded again when a draft got the time it is sent for its Date:
#: that field (and ``date_sent``) is all that differs in the dumps.
GOLDEN18: dict[tuple[str, str], str] = {
    ("eas_sendmail", "a message that is one winmail.dat that stays"): "338ba495c34329edb9772a62",
    ("eas_sendmail", "a winmail.dat among other parts"): "d23ac7fcce22b97d9279ffd5",
    ("eas_sendmail", "a winmail.dat that supplies an html body"): "deffdd3e3d5121ea592a416f",
    ("eas_smartforward", "a forward from a stranger"): "4bb08c2b2f5515d6848b86f5",
    ("eas_smartforward", "a forward from an alias"): "59327bd3e4747158a18097bb",
    ("eas_smartforward", "a forward that is stamped already"): "ace7102f44e97ad4250afc78",
    ("eas_smartforward", "a forward with References already"): "022fea10986c0933dd844692",
    ("eas_smartforward", "a forward, bare LF"): "e608b00c4ebd5544ac32170f",
    ("eas_smartreply", "a reply from a stranger"): "b1e31aa4dfb3a8054764d7af",
    ("eas_smartreply", "a reply from an alias"): "0424f3e061a86cd3cef60bf9",
    ("eas_smartreply", "a reply of text only"): "958c035e335c7444de5e9264",
    ("eas_smartreply", "a reply that is a winmail.dat"): "09d89a44ddcd5432600eb614",
    ("eas_smartreply", "a reply that is stamped already"): "18008895a99df4436584a50b",
    (
        "eas_smartreply",
        "a reply to a source whose Message-ID holds an encoded word",
    ): "7d756287a68e038bcf48ff0d",
    ("eas_smartreply", "a reply to a source with no Message-ID"): "8adc6324d8281443bf39f786",
    ("eas_smartreply", "a reply with 8-bit headers"): "10351552ff519e381351773b",
    ("eas_smartreply", "a reply with In-Reply-To already"): "4322752d5840f8c944f0ffa0",
    ("eas_smartreply", "a reply with References already"): "88d5f00d83301f832fbc4c80",
    ("eas_smartreply", "a reply with a Date and no Message-ID"): "73ac1aa5ef6974eea684dd23",
    ("eas_smartreply", "a reply with a Message-ID and no Date"): "0276095679818513d255fe4a",
    ("eas_smartreply", "a reply with a Resent-Bcc"): "2e0a4c3cca924d262b1a6cca",
    (
        "eas_smartreply",
        "a reply with a Sender that is not the caller's",
    ): "2e0a4c3cca924d262b1a6cca",
    (
        "eas_smartreply",
        "a reply with a word that decodes to a line break",
    ): "398ab9a778943f03387b2dd6",
    ("eas_smartreply", "a reply with html and inline images"): "7139efa46f52220bdfa46192",
    ("eas_smartreply", "a reply with long folded headers"): "22bfdd35f1e30a2edc7812eb",
    ("eas_smartreply", "a reply with long folded headers, unstamped"): "43857fec8b8ceca1601e4da0",
    ("eas_smartreply", "a reply with the caller's own Sender"): "1af59879f715d5244e16b438",
    ("eas_smartreply", "a reply, bare LF"): "2e0a4c3cca924d262b1a6cca",
    ("eas_smartreply", "a reply, lone CR"): "2e0a4c3cca924d262b1a6cca",
    ("eas_smartreply", "a reply, mixed line ends"): "2e0a4c3cca924d262b1a6cca",
    ("eas_smartreply", "a reply, plain"): "2e0a4c3cca924d262b1a6cca",
    ("ews_senditem_edited", "8-bit headers"): "670058c0211612d3161f3218",
    ("ews_senditem_edited", "a body of many lines"): "c550f25ffc2dd614c80666cf",
    ("ews_senditem_edited", "a body with every kind of line break"): "b92a580e899afa7419456a5b",
    ("ews_senditem_edited", "a draft from an alias"): "6b356a86e848960238360194",
    (
        "ews_senditem_edited",
        "a draft with html, inline images and a Bcc",
    ): "f1703e678854f4a9aaecae37",
    ("ews_senditem_edited", "a note with a Bcc"): "d9b2b6adc6915540ac121bfd",
    ("ews_senditem_edited", "a plain note"): "ca880929ac063a196f2eafb7",
    ("ews_senditem_edited", "a winmail.dat"): "16967739fe0dbe3eca07ddac",
    ("ews_senditem_edited", "an html body with line breaks"): "ce170b480ddef240c3399d42",
    ("ews_senditem_edited", "bare LF line ends"): "dda9ce6974bb5e6e63533ec5",
    ("ews_senditem_edited", "html with inline images"): "1367e6080d8688e6bbd86819",
    ("ews_senditem_edited", "lone CR line ends"): "7f9ee213f52424c332dd0955",
    ("ews_senditem_edited", "long folded headers"): "9e963e4ba0ffd84fbd24e864",
    ("ews_senditem_edited", "three photos of 0 bytes"): "03e0e120154f78843a3a97f7",
    ("ews_senditem_edited", "three photos of 1 bytes"): "e969813ddc8749f8e0f9057f",
    ("ews_senditem_edited", "three photos of 113 bytes"): "6195630e48e25fb1decf739e",
    ("ews_senditem_edited", "three photos of 114 bytes"): "0664ca38fe7bc19f08ed656d",
    ("ews_senditem_edited", "three photos of 115 bytes"): "b84923a747e969e753b30411",
    ("ews_senditem_edited", "three photos of 116736 bytes"): "c579fdeefbb76004b71bf762",
    ("ews_senditem_edited", "three photos of 1823 bytes"): "74d525e8d7d7155e5dc8700b",
    ("ews_senditem_edited", "three photos of 1824 bytes"): "6e30f9d4e352a71365507e9d",
    ("ews_senditem_edited", "three photos of 1825 bytes"): "96406ea3d8fb0d5ee33eb875",
    ("ews_senditem_edited", "three photos of 2 bytes"): "c1da4b101bba96f2c02a6feb",
    ("ews_senditem_edited", "three photos of 3 bytes"): "a06f74d53b8649e44bf67a89",
    ("ews_senditem_edited", "three photos of 56 bytes"): "3bf6884c0022c5f9a89b6082",
    ("ews_senditem_edited", "three photos of 57 bytes"): "254b6723fb1ba1b02e182da4",
    ("ews_senditem_edited", "three photos of 58 bytes"): "70acfd84f08094e09db1740c",
    ("ews_senditem_edited", "three photos of 58367 bytes"): "be02cb7ac8f6311856ca1e06",
    ("ews_senditem_edited", "three photos of 58368 bytes"): "3aab31ee7287a6768e32291d",
    ("ews_senditem_edited", "three photos of 58369 bytes"): "4e1a5a6b6d10b9c672bbc019",
    ("inbound", "a bare LF message with a winmail.dat"): "07d8d2ebd82ef66c6d92e2d1",
    ("inbound", "a message that is one winmail.dat"): "62a6ca42e453badd9758fc19",
    ("inbound", "a message that is one winmail.dat of several files"): "1a6110f0670c6ce5299c8309",
    ("inbound", "a message that is one winmail.dat that stays"): "3923f9d35beb5d4144ec764d",
    ("inbound", "a message that is one winmail.dat with a body"): "5eb49e83b9731be3b8f58360",
    ("inbound", "a message that is one winmail.dat, bare LF"): "d4daeeac57de92872ebc481a",
    ("inbound", "a winmail.dat among other parts"): "7c91a7fa2426bcab6e483c1e",
    ("inbound", "a winmail.dat in an inner multipart"): "a7a97089d74913286be614a8",
    ("inbound", "a winmail.dat of files around the base64 line"): "2a490c76e80e0f74f870064e",
    ("inbound", "a winmail.dat of files around the composer's piece"): "f5172d36fc84a3fc6e00225b",
    ("inbound", "a winmail.dat that supplies an html body"): "2f8d3ef4ed78301d684f2cfb",
    ("inbound", "a winmail.dat that supplies an rtf body"): "b4854ab5007414a5f4e76c93",
    ("inbound", "a winmail.dat with a body and a part that stays"): "86574e67c7bd81b03e54cae0",
    ("inbound", "a winmail.dat with a part that stays"): "ff04eb80a667ab14f242053a",
    ("inbound", "a winmail.dat with names that need encoding"): "a2d4b28130e84a9fab44c814",
    ("inbound", "a winmail.dat with typed files"): "3737e798c9add98c7bdc69a8",
    ("inbound", "two winmail.dat parts"): "5710021b4c302da31f5e2576",
    ("web_send_edited", "a body of many paragraphs"): "9d414862fc4760bc6dd34908",
    ("web_send_edited", "an alias From"): "4f003754db9a2160129c64e6",
    ("web_send_edited", "an html body with line breaks"): "95abfb4b0faf9e57c86b019e",
    ("web_send_edited", "files of 1 bytes"): "ff2fa96caec847f18597222a",
    ("web_send_edited", "files of 113 bytes"): "ef2ead972817798b5691cc46",
    ("web_send_edited", "files of 114 bytes"): "453f2d961cdda88f663512ee",
    ("web_send_edited", "files of 115 bytes"): "356a6150ec2c57e9d046aee7",
    ("web_send_edited", "files of 116736 bytes"): "8677936c62fbc9dc0e299689",
    ("web_send_edited", "files of 14000 bytes"): "0b3dff4bc82c81fa21bf0416",
    ("web_send_edited", "files of 1823 bytes"): "da0aa5185b1580262a9a9718",
    ("web_send_edited", "files of 1824 bytes"): "88080feb92e226121200106a",
    ("web_send_edited", "files of 1825 bytes"): "c6809e25938b70c2c53f56be",
    ("web_send_edited", "files of 2 bytes"): "7acb5bdd9406b2934b39f56d",
    ("web_send_edited", "files of 3 bytes"): "db9c660be0356b02502a5fe4",
    ("web_send_edited", "files of 56 bytes"): "1ed5991795d5eb000f61c3ee",
    ("web_send_edited", "files of 57 bytes"): "b9c4baca7c5fa7d30477fe31",
    ("web_send_edited", "files of 58 bytes"): "5af53759caa768d6b3873941",
    ("web_send_edited", "files of 58367 bytes"): "6d648a71721a36bbba1f04d2",
    ("web_send_edited", "files of 58368 bytes"): "5f7672c8386ef57ea5924cec",
    ("web_send_edited", "files of 58369 bytes"): "5d0b04d3d28abc5146f1f663",
    ("web_send_edited", "no Bcc"): "244c54f3cb5efefbaefbc9d8",
    ("web_send_edited", "no files"): "48767083fef07a7eed0dddfb",
}


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


@pytest.mark.parametrize(
    ("path", "shape"), sc.CASES_218, ids=[f"{p}: {s}" for p, s in sc.CASES_218]
)
@big_body
async def test_what_is_stored_and_sent_is_what_the_code_before_stored_and_sent(
    path: str, shape: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every path of this change on its shapes (``one_reading_scenarios.MATRIX_218``): the wire
    message and the queue, the rows of every copy (item, recipients, attachments, properties), the
    answer the client got and the refusals logged, and for a received copy with a TNEF expansion
    what a client that reads the MIME is served of it, digested. The digests are those of the code
    before this change."""
    result = await sc.run_case_218(path, shape, tmp_path, monkeypatch)
    digest = sc.digest(result)
    if GOLDEN_DIR:
        out = Path(GOLDEN_DIR)
        out.mkdir(parents=True, exist_ok=True)
        (out / f"{_slug(path)}--{_slug(shape)}.json").write_text(
            json.dumps(result, indent=1, sort_keys=True, default=str), encoding="utf-8"
        )
        with open(out / "golden.txt", "a", encoding="utf-8") as table:
            table.write(f"{path}|{shape}|{digest}\n")
        return
    assert GOLDEN18, "the digests of the code before this change have not been recorded"
    assert digest == GOLDEN18[(path, shape)], f"{path} / {shape}: {digest}"


# --------------------------------------------------------------------------- #
# A SmartReply: the threading stamp and the wire message's edit, one copy
# --------------------------------------------------------------------------- #

#: The edits that come first in the one-copy edit: the threading stamp (the reason for it), and the
#: other edits a send makes, so that the helper is pinned for any two.
FIRST_EDITS: dict[str, tuple[Sequence[str], Sequence[tuple[str, str]]]] = {
    "the threading stamp": ((), (("In-Reply-To", "<s@x>"), ("References", "<s@x>"))),
    "a stamp that is long": ((), (("In-Reply-To", "<" + "i" * 130 + "@x>"),)),
    "a From set": (("From",), (("From", ALICE),)),
    "a Sender dropped and a Date written": (
        ("Sender",),
        (("Date", "Mon, 26 Oct 2026 10:00:00 +0000"),),
    ),
}
#: What the second edit asks of the header block of the first one's result.
SECOND_EDITS: dict[str, Callable[[Any], tuple[Sequence[str], Sequence[tuple[str, str]]]]] = {
    "the wire message's edit": lambda head: submission._transmission_edit(head, "example.com"),
    "nothing": lambda head: ((), ()),
    "the Bcc stripped": lambda head: (REMOVE_BCC, ()),
    "a stamp": lambda head: ((), STAMPS),
    "a name that is not there removed": lambda head: (("X-Not-There",), ()),
    "a From set": lambda head: (("From",), (("From", BOB),)),
    "a second Date": lambda head: ((), (("Date", "Mon, 26 Oct 2026 10:00:00 +0000"),)),
}


@pytest.fixture
def whole_message_calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every time a header edit gave up on the header block and parsed and wrote the whole message
    (the old way), by the server's ``edit_headers``."""
    calls: list[str] = []
    real = headeredit._whole_message

    def watched(raw: bytes, removed: Sequence[str], added: Sequence[tuple[str, str]]) -> bytes:
        calls.append("whole")
        return real(raw, removed, added)

    monkeypatch.setattr(headeredit, "_whole_message", watched)
    return calls


def two_edits(
    raw: bytes,
    first: tuple[Sequence[str], Sequence[tuple[str, str]]],
    then: Callable[[Any], tuple[Sequence[str], Sequence[tuple[str, str]]]],
) -> bytes:
    """The two edits one after the other, each made by ``edit_headers`` (pinned by the header-block
    tests): what a SmartReply and the wire message did before this change."""
    middle = headeredit.edit_headers(raw, remove=first[0], add=first[1])
    head = parse_bytes(header_section(middle), SMTP_POLICY)
    remove, add = then(head)
    return headeredit.edit_headers(middle, remove=remove, add=add)


@pytest.mark.usefixtures("fixed_clock")
@pytest.mark.parametrize("name", list(CORPUS))
def test_the_one_copy_edit_is_the_two_edits_one_after_the_other(
    name: str, whole_message_calls: list[str]
) -> None:
    """For every shape of the corpus (CRLF, bare LF, lone CR, mixed line ends, a lone CR hiding a
    Bcc, folded and repeated headers, a header block with no body, 8-bit names, lines the parser
    leaves out of the fields), every edit that may come first and every edit that may follow it: the
    bytes are those of the two edits made one after the other, wherever the one-copy edit makes
    them, and it makes them wherever neither edit gave up on the header block or raised."""
    raw = CORPUS[name]
    for first_name, first in FIRST_EDITS.items():
        for second_name, then in SECOND_EDITS.items():
            where = (name, first_name, second_name)
            whole_message_calls.clear()
            expected = outcome(two_edits, raw, first, then)
            gave_up = bool(whole_message_calls)
            whole_message_calls.clear()
            got = headeredit.edit_headers_in_one_copy(raw, first, then)
            assert whole_message_calls == [], where  # (it never parses the message whole)
            if expected[0] == "ok" and not gave_up:
                assert got == expected[1], where
            else:
                assert got is None, where


def test_the_one_copy_edit_is_not_made_for_an_edit_that_changes_nothing() -> None:
    raw = CORPUS["complete; plain"]
    assert headeredit.edit_headers_in_one_copy(raw, ((), ()), lambda head: ((), ())) is None
    assert headeredit.edit_headers_in_one_copy(raw, (("X-Not",), ()), lambda head: ((), ())) is None


@pytest.mark.usefixtures("fixed_clock")
@pytest.mark.parametrize("name", list(CORPUS))
def test_the_wire_edit_with_a_threading_stamp_is_the_threading_and_then_the_wire_edit(
    name: str,
) -> None:
    """``_edit_for_transmission(raw, domain, thread=...)`` against ``_thread_from_source`` followed
    by the plain ``_edit_for_transmission``, on every shape of the corpus (a message the client
    threaded already is threaded no more, and a stamp the one-copy edit cannot make is made in
    two)."""

    raw = defang_headers(CORPUS[name])
    fields = sendmail._threading_stamp(raw, "<src@example.com>")
    old = outcome(
        lambda: submission._edit_for_transmission(
            sendmail._thread_from_source(raw, "<src@example.com>"), "example.com"
        )
    )
    new = outcome(lambda: submission._edit_for_transmission(raw, "example.com", thread=fields))
    assert new == old, name


@pytest.mark.usefixtures("fixed_clock")
@pytest.mark.parametrize("name", list(CORPUS))
@pytest.mark.parametrize("reading", [False, True])
def test_a_submission_with_a_threading_stamp_is_that_of_the_threaded_message(
    name: str, reading: bool
) -> None:
    """``prepare_submission(raw, thread=...)`` against ``prepare_submission`` of the threaded
    message: the same wire message, the same envelope, the same Bcc rows, the same sender, on every
    shape of the corpus, with and without a reading of the message to take them from. A message that
    is not CRLF throughout is threaded first (its recipients and Bcc rows are read from the message
    the threading made CRLF)."""

    raw = defang_headers(CORPUS[name])
    fields = sendmail._threading_stamp(raw, "<src@example.com>")
    try:
        read = MessageReading.of(raw) if reading else None
    except Exception:  # noqa: BLE001 - a shape the reading cannot handle: no reading
        read = None

    def made(message: bytes, **kw: Any) -> tuple[Any, ...]:
        ready = submission.prepare_submission(
            message, sender=ALICE, read_wire_copy=False, reading=read, **kw
        )
        return ready.wire_mime, ready.envelope_recipients, ready.blind, ready.sender

    threaded = sendmail._thread_from_source(raw, "<src@example.com>")
    old = outcome(made, threaded)
    new = outcome(lambda: made(raw, **({"thread": fields} if fields else {})))
    assert new == old, name


@dataclass
class Spied:
    """What ``prepare_submission`` was handed by a reply: the threading fields (``thread``), the
    message (``raw``), and how often the one-copy edit was asked for."""

    thread: list[tuple[tuple[str, str], ...]]
    raw: list[bytes]
    one_pass: int = 0


async def run_reply(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    client_mime: bytes,
    *,
    source_id: str | None = sc.SOURCE_ID,
    forward: bool = False,
) -> Spied:
    """A SmartReply (or SmartForward) of ``client_mime`` through the server, with the hand-over to
    ``prepare_submission`` watched."""

    spied = Spied([], [])
    prepare = sendmail.prepare_submission
    one_copy = submission.edit_headers_in_one_copy

    def watched_prepare(raw_mime: bytes, **kw: Any) -> Any:
        spied.thread.append(tuple(kw.get("thread", ())))
        spied.raw.append(raw_mime)
        return prepare(raw_mime, **kw)

    def watched_one_copy(*args: Any, **kw: Any) -> Any:
        spied.one_pass += 1
        return one_copy(*args, **kw)

    monkeypatch.setattr(sendmail, "prepare_submission", watched_prepare)
    monkeypatch.setattr(submission, "edit_headers_in_one_copy", watched_one_copy)
    with sc.scenario_world(tmp_path, monkeypatch) as (env, _logs):
        try:
            if forward:
                await sc.eas_smartforward(env, client_mime)
            else:
                await sc.eas_smartreply_to(env, client_mime, source_id)
        finally:
            if env.client is not None:
                await env.client.close()
    return spied


THREADED = b"In-Reply-To: <source-1@remote.example>"


@pytest.mark.parametrize(
    "shape",
    [
        "a reply, plain",
        "a reply that is stamped already",
        "a reply from an alias",
        "a reply with the caller's own Sender",
        "a reply with a Resent-Bcc",
        "a reply of text only",
        "a reply with html and inline images",
    ],
)
async def test_a_reply_the_gate_leaves_alone_has_its_stamp_written_by_the_wire_edit(
    shape: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The common case: the gate has nothing to write, no attachment is merged, the message is CRLF:
    ``prepare_submission`` is handed the message as the client sent it and the two fields, and makes
    the wire message in the one pass."""
    spied = await run_reply(tmp_path, monkeypatch, sc.REPLY_SHAPES[shape]())
    assert [len(thread) for thread in spied.thread] == [2], shape
    assert spied.thread[0] == (
        ("In-Reply-To", sc.SOURCE_ID),
        ("References", sc.SOURCE_ID),
    ), shape
    assert THREADED not in spied.raw[0], shape
    assert spied.one_pass == 1, shape


@pytest.mark.parametrize(
    "shape",
    [
        "a reply from a stranger",
        "a reply with a Sender that is not the caller's",
    ],
)
async def test_a_reply_the_gate_rewrites_is_threaded_before_the_gate_as_it_always_was(
    shape: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gate writes its From and Sender last in the header block, after the threading stamp:
    where it changes the block the stamp is written first, in a copy of its own, and the wire
    message is made of the gated message in the one pass of its own edit."""
    spied = await run_reply(tmp_path, monkeypatch, sc.REPLY_SHAPES[shape]())
    assert spied.thread == [()], shape
    assert THREADED in spied.raw[0], shape
    assert spied.one_pass == 0, shape


@pytest.mark.parametrize(
    ("shape", "source_id"),
    [
        ("a reply with In-Reply-To already", sc.SOURCE_ID),
        ("a reply with References already", sc.SOURCE_ID),
        ("a reply to a source with no Message-ID", None),
    ],
)
async def test_a_reply_with_nothing_to_stamp_has_nothing_to_write(
    shape: str, source_id: str | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spied = await run_reply(tmp_path, monkeypatch, sc.REPLY_SHAPES[shape](), source_id=source_id)
    assert spied.thread == [()], shape
    assert spied.one_pass == 0, shape


@pytest.mark.parametrize(
    ("shape", "source_id"),
    [
        ("a reply, bare LF", sc.SOURCE_ID),
        ("a reply, lone CR", sc.SOURCE_ID),
        ("a reply, mixed line ends", sc.SOURCE_ID),
        ("a reply to a source whose Message-ID holds an encoded word", sc.ODD_SOURCE_ID),
    ],
)
async def test_a_reply_the_one_pass_cannot_be_shown_for_is_threaded_first_by_the_submission(
    shape: str, source_id: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A message that is not CRLF throughout (its recipients and Bcc rows are read from the message
    the threading made CRLF), or a stamp that holds an encoded word (the defang of the header block
    reads it): ``prepare_submission`` is handed the fields and threads the message first, in a copy
    of its own, as the reply was threaded before. The one-copy edit is not asked for."""
    spied = await run_reply(tmp_path, monkeypatch, sc.REPLY_SHAPES[shape](), source_id=source_id)
    assert [len(thread) for thread in spied.thread] == [2], shape
    assert spied.one_pass == 0, shape


async def test_a_forward_that_merges_attachments_is_threaded_before_the_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The merge is made of the threaded message (the client's text, threaded, parsed and written
    again with the source's files), so the stamp is written before it, as it always was."""
    spied = await run_reply(
        tmp_path, monkeypatch, sc.FORWARD_SHAPES["a forward from an alias"](), forward=True
    )
    assert spied.thread == [()]
    assert b"In-Reply-To" in spied.raw[0]
    assert spied.one_pass == 0


def test_the_gate_decision_is_the_gates_own() -> None:
    """``gate_changes_headers`` asks what ``gate_send_identity`` would do, without doing it: for
    every shape of the corpus and a caller who owns the shape's From, one who does not, and one who
    may send on behalf of it. (The shape is first written as every door writes it before the gate
    reads it: defanged, and with a field in the obsolete syntax written in the current one:
    bytes the gate would change besides the From and the Sender that this asks of.)"""

    identities = {
        "owner": CallerIdentity(1, ALICE, frozenset({ALICE, "ali@example.com"}), ()),
        "someone else": CallerIdentity(2, BOB, frozenset({BOB}), ()),
        "a delegate": CallerIdentity(3, BOB, frozenset({BOB}), ((ALICE, ALICE),)),
    }
    for name, raw in CORPUS.items():
        for who, identity in identities.items():
            raw = straighten_headers(defang_headers(raw))
            gated = sendidentity.gate_send_identity(identity, raw)
            assert sendidentity.gate_changes_headers(identity, raw) is (gated is not raw), (
                name,
                who,
            )


# --------------------------------------------------------------------------- #
# A draft edited since it was stored: composed once, CRLF, and the bytes let go of
# --------------------------------------------------------------------------- #


LINE = 57  # bytes of a file to a line of its base64 (76 characters)
PIECE = LINE * 1024  # the bytes of a file the composer writes at a time
#: A base64 line that is a file's placeholder (``pyx-file-000000``): a body with such a line makes
#: the composer compose the message the long way.
PLACEHOLDER_LINE = binascii.b2a_base64(b"pyx-file-000000", newline=False).decode()

#: Bodies of a draft by name: every line break a body may hold, text that needs encoding, and a
#: long one.
BODIES: dict[str, str] = {
    "empty": "",
    "one line": "Hello, Bob.",
    "LF lines": "one\ntwo\nthree\n",
    "CRLF lines": "one\r\ntwo\r\nthree\r\n",
    "lone CRs": "one\rtwo\rthree",
    "a lone CR before a CRLF": "one\r\r\ntwo\r\n\rthree",
    "every kind": "one\r\n\r\ntwo\nthree\rfour\r\n\nfive\r\r\nsix\r\n",
    "blank lines at the end": "text\n\n\n\r\n\r",
    "only line breaks": "\n\n\r\n\r",
    "non-ASCII": "café ☃ naïve\nsecond line é\r\nthird",
    "long non-ASCII lines": "é" * 300 + "\n" + "ö" * 4000 + "\n" + "tail",
    "a long line": "word " * 600,
    "many lines": "".join(f"line {n} of the body\n" for n in range(3000)),
    "a placeholder's line": f"before\n{PLACEHOLDER_LINE}\nafter",
}
HTMLS: dict[str, str] = {
    "html": "<p>Hello <b>Bob</b></p>\n<p>café ☃</p>",
    "html with every kind of line break": "<p>one</p>\r\n<p>two</p>\r<p>three</p>\n\r\n",
    "html with a long line": "<p>" + "word " * 800 + "</p>",
}


def file_row(
    name: str,
    size: int,
    *,
    kind: str = "image/jpeg",
    inline: bool = False,
    cid: str | None = None,
    location: str | None = None,
    seed: int = 3,
) -> tuple[str, str, bytes, bool, str | None, str | None]:
    return name, kind, random.Random(seed + size).randbytes(size), inline, cid, location


def draft_of(
    body: str,
    *,
    html: bool = False,
    files: Sequence[tuple[str, str, bytes, bool, str | None, str | None]] = (),
    to: Sequence[str] = (BOB,),
    cc: Sequence[str] = (),
    bcc: Sequence[str] = (),
    reply_to: Sequence[str] = (),
    from_row: tuple[str, str] | None = None,
    sender_row: tuple[str, str] | None = None,
    props: Sequence[tuple[str, str]] = (),
    subject: str = "A draft",
) -> Any:
    """A TRANSIENT item made of a snapshot: a draft with these rows, as the send makes one."""
    rows = [(RecipientType.TO, address, "") for address in to]
    rows += [(RecipientType.CC, address, "") for address in cc]
    rows += [(RecipientType.BCC, address, "") for address in bcc]
    rows += [(RecipientType.REPLY_TO, address, "") for address in reply_to]
    if from_row is not None:
        rows.append((RecipientType.ORIG, from_row[0], from_row[1]))
    if sender_row is not None:
        rows.append((RecipientType.SENDER, sender_row[0], sender_row[1]))
    snapshot = outgoing.DraftSnapshot(
        item_id=1,
        mid=1,
        change_number=1,
        message_class="IPM.Note",
        subject=subject,
        body=body,
        native_body_type=2 if html else 1,
        mime_blob=None,
        folder_role="drafts",
        owner_address=ALICE,
        recipients=tuple(outgoing.DraftRecipient(int(kind), a, n) for kind, a, n in rows),
        attachments=tuple(
            outgoing.DraftAttachment(n, name, kind, cid, location, inline, len(data), data)
            for n, (name, kind, data, inline, cid, location) in enumerate(files)
        ),
        properties=tuple(outgoing.DraftProperty(key, value) for key, value in props),
    )
    return outgoing.draft_from_snapshot(snapshot)


PREVIOUS = (
    b"From: Alice <alice@example.com>\r\nTo: bob@example.com\r\nSubject: Old\r\n"
    b"Date: Wed, 14 Oct 2026 10:00:00 +0000\r\nMessage-ID: <old-1@example.com>\r\n"
    b"X-Mailer: PhoneMail 1.0\r\nThread-Topic: Old\r\nImportance: high\r\n"
    b"References: <a@x> <b@x>\r\nMIME-Version: 1.0\r\nContent-Type: text/plain\r\n\r\nold\r\n"
)
FILES = {
    "no files": (),
    "one small file": (file_row("a.jpg", 100),),
    "three files": (
        file_row("a.jpg", 9_000),
        file_row("b.png", 1, kind="image/png"),
        file_row("c.bin", 57),
    ),
    "an empty file": (file_row("empty.bin", 0),),
    "a text file and a message": (
        file_row("notes.txt", 700, kind="text/plain"),
        file_row("m.eml", 300, kind="message/rfc822"),
    ),
    "inline images": (
        file_row("logo.png", 400, kind="image/png", inline=True, cid="logo"),
        file_row("two.png", 80, kind="image/png", inline=True, cid="two", location="http://x/two"),
        file_row("doc.pdf", 5_000, kind="application/pdf"),
    ),
    "names that need encoding": (
        file_row("Zoë ü.pdf", 90, kind="application/pdf"),
        file_row("日本語 report.txt", 90, kind="text/plain"),
        file_row('q"uote; semi.bin', 90, kind="application/octet-stream"),
        file_row("n" * 120 + ".bin", 90),
        file_row("", 90),
    ),
    "a type with no subtype": (file_row("x", 50, kind="weird"), file_row("y", 50, kind="")),
    **{
        f"files of {size} bytes": (file_row("p1.jpg", size), file_row("p2.jpg", size + 1))
        for size in (
            1,
            2,
            3,
            56,
            57,
            58,
            113,
            114,
            115,
            1823,
            1824,
            1825,
            PIECE - 1,
            PIECE,
            PIECE + 1,
        )
    },
    "a file of two pieces": (file_row("big.jpg", 2 * PIECE + 5),),
}


def drafts_corpus() -> dict[str, tuple[dict[str, Any], bytes | None, bool]]:
    """name -> (the draft's rows, the previous MIME, whether a Bcc header is written)."""
    corpus: dict[str, tuple[dict[str, Any], bytes | None, bool]] = {}
    for name, body in BODIES.items():
        corpus[f"text: {name}"] = ({"body": body}, None, False)
    for name, body in HTMLS.items():
        corpus[f"html: {name}"] = ({"body": body, "html": True}, None, False)
    for name, files in FILES.items():
        corpus[f"files: {name}"] = (
            {"body": "Photos attached.\nBye\r\n", "files": files},
            None,
            False,
        )
        corpus[f"html files: {name}"] = (
            {"body": "<p>Hi</p>", "html": True, "files": files},
            None,
            True,
        )
    for body in ("one\r\ntwo\rthree\nfour", f"x\n{PLACEHOLDER_LINE}\ny"):
        for html in (False, True):
            corpus[f"a body with files: {html} {body[:6]!r}"] = (
                {"body": body, "html": html, "files": FILES["three files"]},
                None,
                False,
            )
    corpus["recipients: all kinds, Bcc written"] = (
        {
            "body": "hi",
            "to": ("bob@example.com", "carol@remote.example"),
            "cc": ("dan@remote.example",),
            "bcc": ("erin@remote.example", "frank@remote.example"),
            "reply_to": ("replies@example.com",),
        },
        None,
        True,
    )
    corpus["recipients: all kinds, Bcc left out"] = (
        corpus["recipients: all kinds, Bcc written"][0],
        None,
        False,
    )
    corpus["an alias From and a Sender"] = (
        {
            "body": "hi",
            "from_row": ("Ali <ali@example.com>", ""),
            "sender_row": ("alice@example.com", "Alice"),
            "bcc": ("erin@remote.example",),
        },
        None,
        True,
    )
    corpus["a From with a name that needs encoding"] = (
        {"body": "hi", "from_row": ("alice@example.com", "Zoë Ünder, Esq.")},
        None,
        False,
    )
    corpus["a previous MIME"] = (
        {"body": "new text", "files": FILES["three files"]},
        PREVIOUS,
        False,
    )
    corpus["a previous MIME, html"] = ({"body": "<p>new</p>", "html": True}, PREVIOUS, True)
    corpus["properties stated"] = (
        {
            "body": "hi",
            "props": (
                (compose.MSG_IMPORTANCE, "High"),
                (compose.MSG_SENSITIVITY, "Private"),
                (compose.MSG_READ_RECEIPT, "true"),
                (compose.MSG_REFERENCES, "<a@x>\r\n <b@x>"),
                (compose.MSG_IN_REPLY_TO, "<b@x>"),
            ),
        },
        PREVIOUS,
        False,
    )
    corpus["a subject that needs encoding"] = (
        {"body": "hi", "subject": "Réunion ☃ " + "x" * 90},
        None,
        False,
    )
    return corpus


DRAFTS = drafts_corpus()


def _short(value: object) -> str:
    """A short digest of what a call answered (``outcome``) or of bytes."""
    return hashlib.sha256(repr(value).encode("utf-8", "surrogatepass")).hexdigest()[:24]


#: DRAFTS name -> the digest of the outcome of ``compose_from_store``, recorded from the output of
#: the old composer (it was proven byte-equal).
GOLDEN_COMPOSED: dict[str, str] = {
    "text: empty": "25340b03d414523fb58ceadf",
    "text: one line": "02c1c6eec2045995c0cc667c",
    "text: LF lines": "f90ae64a8cd6c939f67a973d",
    "text: CRLF lines": "f90ae64a8cd6c939f67a973d",
    "text: lone CRs": "f90ae64a8cd6c939f67a973d",
    "text: a lone CR before a CRLF": "21c6e9cb9576d4ce2c9669b0",
    "text: every kind": "181f6b67bac2b237642d54f6",
    "text: blank lines at the end": "8369e736f7f09de062ccf3a8",
    "text: only line breaks": "f8609845307411b26b127013",
    "text: non-ASCII": "3890c9aeab42550c7c7ea193",
    "text: long non-ASCII lines": "486160c7c881199cbb2bf316",
    "text: a long line": "03e60801ca7741e869b18277",
    "text: many lines": "685e0a31207e599b82120145",
    "text: a placeholder's line": "e597859a6b16af7149aefc1c",
    "html: html": "5680c797fa110e086a5d2a52",
    "html: html with every kind of line break": "2b4aa65be95a423ae2958ba7",
    "html: html with a long line": "0c7c10f0320f24d06901d3a7",
    "files: no files": "05847e6ddf2e941b2111f018",
    "html files: no files": "90e40ba2605f728d0e62302d",
    "files: one small file": "fb72b71588e1c03ec52eb9cf",
    "html files: one small file": "c808f1c7da86b7fd34c4ad07",
    "files: three files": "80f1a117f78e155338e2239d",
    "html files: three files": "9dd1024f7455d70634c5e568",
    "files: an empty file": "9b9f63f24a6ac9263f123cbd",
    "html files: an empty file": "3f845b4fd5faf1243ea2fd84",
    "files: a text file and a message": "0788e74fe14bf193a3b2a367",
    "html files: a text file and a message": "0492085d1b7f62908e26bc19",
    "files: inline images": "6115eaa49ed434eb7f7e45c8",
    "html files: inline images": "03c236151271e98e0acd679a",
    "files: names that need encoding": "07ec76dac8d84819e27cea62",
    "html files: names that need encoding": "6c5ba5ca296ac4f5b092a468",
    "files: a type with no subtype": "d5e32a1316e815a26529ca9e",
    "html files: a type with no subtype": "71f1f893f5670dbfcc2fee90",
    "files: files of 1 bytes": "fc2e27ccf093f5010f51b473",
    "html files: files of 1 bytes": "540ffbfb97d861c54151cf1b",
    "files: files of 2 bytes": "3681b527af682827b5f5e11c",
    "html files: files of 2 bytes": "730f994febfb9ef34e462c1e",
    "files: files of 3 bytes": "e95981c85344fdd61ba0c4d0",
    "html files: files of 3 bytes": "e0f19b394aa9aa2a776a40de",
    "files: files of 56 bytes": "344ce6f8c733e56ad3b93565",
    "html files: files of 56 bytes": "d2b664d493d30e8c5f13c412",
    "files: files of 57 bytes": "153a8f6834130ce85095e7ab",
    "html files: files of 57 bytes": "eac72ec25f9d992775074161",
    "files: files of 58 bytes": "28c4b1f27a0685bfe77c5935",
    "html files: files of 58 bytes": "25c33cc8f2410abd8c0d014c",
    "files: files of 113 bytes": "e6273f43d2f3f82d2b2da7b0",
    "html files: files of 113 bytes": "f981d9b896dfe18b3d896a92",
    "files: files of 114 bytes": "a665649e2dee1e724dfc2085",
    "html files: files of 114 bytes": "75c392d13ce774691b22f8b5",
    "files: files of 115 bytes": "e9538467538b841d3d18232d",
    "html files: files of 115 bytes": "550fbfee0d339cafe089c2e8",
    "files: files of 1823 bytes": "916e7471155571a9c3b870d4",
    "html files: files of 1823 bytes": "d5bead5487fb5822877e5a7d",
    "files: files of 1824 bytes": "927efcb8d4c78f31aced323a",
    "html files: files of 1824 bytes": "e550fae187306cc3503c5024",
    "files: files of 1825 bytes": "24b7d910fdfd967e40f98b6a",
    "html files: files of 1825 bytes": "0ba49ae3b13ad00f7be49f92",
    "files: files of 58367 bytes": "2422f1fe08bbfc952b001464",
    "html files: files of 58367 bytes": "83970ae6e43ad80c0e085ffe",
    "files: files of 58368 bytes": "1c9ee8555dea4c3cbb5eb79a",
    "html files: files of 58368 bytes": "cda12e80655348f82ca050d8",
    "files: files of 58369 bytes": "7507feb3ca52d647989e73e7",
    "html files: files of 58369 bytes": "77aa642145e677e9190296c2",
    "files: a file of two pieces": "363aa666d91fa6caaaaf4fc0",
    "html files: a file of two pieces": "05a4429a39e17224accfa548",
    "a body with files: False 'one\\r\\nt'": "f19f94b4990aea3ea4c82c3c",
    "a body with files: True 'one\\r\\nt'": "c87483b8a259f6ed59c0baaf",
    "a body with files: False 'x\\ncHl4'": "1fb471d8adc77b92920b99f4",
    "a body with files: True 'x\\ncHl4'": "1b0120ac491eab11447e762f",
    "recipients: all kinds, Bcc written": "108bcdbaa5a50395c800b15e",
    "recipients: all kinds, Bcc left out": "66cbb778c98cb8ce375ed9c7",
    "an alias From and a Sender": "f0b172cf1a209d706ff3b481",
    "a From with a name that needs encoding": "aceefbb20baa73d89a746f57",
    "a previous MIME": "99b416a40654ea55c4382d52",
    "a previous MIME, html": "07f76e3d01082460a5b7e5f7",
    "properties stated": "6bc0826516ce974ee6736423",
    "a subject that needs encoding": "1ebc515da18b5e5b19d4fb47",
}
#: The outcome of ``expand_mime`` on every plan of PLANS, digested, recorded the same way.
#: (The digest moved when the corpus's real-looking addresses were replaced by example ones: the
#: To and From lines of 481 of the 662 outcomes differ from the earlier record in the address only.)
GOLDEN_EXPANDED = "5dec748b429d4ebad744c5e8"
#: The bytes of ``AttachedFiles.as_bytes()`` of the files of the test below, per policy.
GOLDEN_ATTACHED: dict[str, str] = {
    "smtp": "081d1cdebc36ee7dfc875f0e",
    "default": "764e99395dd5db6462b54fce",
}


@pytest.fixture
def pinned_boundaries(monkeypatch: pytest.MonkeyPatch) -> None:
    """The multipart boundary the generator draws, the same for the old composer and the new."""
    monkeypatch.setattr(random, "randrange", lambda _n: 123456789)


@pytest.mark.usefixtures("pinned_boundaries")
@pytest.mark.parametrize("name", list(DRAFTS))
def test_a_draft_composed_crlf_is_the_composed_draft_made_crlf(name: str) -> None:
    """``compose_crlf_from_store`` is ``crlf_endings`` of the message ``compose_from_store`` writes
    (LF line ends), byte for byte, and that message is as recorded from the old composer
    (``GOLDEN_COMPOSED``: the copy of the old composer was retired). On bodies
    with
    every line break in them (a lone CR, a CR before a CRLF, a long line, text that needs
    quoted-printable or base64), HTML, files of every size around the base64 line and the
    composer's piece, inline images, text and message attachments, names that need encoding, a Bcc,
    an alias From and a Sender, a previous MIME and stated properties, and a body that holds the
    line a file's placeholder is (the composer then composes the long way)."""
    rows, previous, bcc_header = DRAFTS[name]
    item = draft_of(**rows)
    mailbox = item.folder.mailbox
    now = outcome(
        compose.compose_from_store, mailbox, item, previous=previous, bcc_header=bcc_header
    )
    crlf = outcome(
        compose.compose_crlf_from_store, mailbox, item, previous=previous, bcc_header=bcc_header
    )
    assert _short(now) == GOLDEN_COMPOSED.get(name), (name, _short(now))
    if now[0] == "ok":
        assert crlf == ("ok", crlf_endings(now[1])), name
    else:
        assert crlf == now, name


def test_a_message_composed_crlf_has_no_bare_line_end_anywhere() -> None:
    """Whatever the body holds: the message a send reads and relays is CRLF throughout."""

    for name, (rows, previous, bcc_header) in DRAFTS.items():
        item = draft_of(**rows)
        composed = compose.compose_crlf_from_store(
            item.folder.mailbox, item, previous=previous, bcc_header=bcc_header
        )
        assert headeredit.crlf_throughout(composed), name


@pytest.mark.usefixtures("pinned_boundaries")
def test_the_attached_files_of_a_message_with_crlf_line_ends_are_written_crlf_too() -> None:
    """``AttachedFiles`` over a message of the SMTP policy (its skeleton is CRLF already) writes the
    bytes of ``crlf_endings`` of its LF message, and over the policy that writes LF the same; the
    LF message is as the old class wrote it (recorded)."""

    files = [
        outgoing.DraftAttachment(
            n, f"f{n}.bin", "application/octet-stream", None, None, False, s, d
        )
        for n, (s, d) in enumerate(
            (size, random.Random(size).randbytes(size)) for size in (0, 1, 57, 58, 1824, PIECE + 1)
        )
    ]

    def message(policy: Any) -> EmailMessage:
        composed = EmailMessage(policy=policy)
        composed["From"] = ALICE
        composed["To"] = BOB
        composed.set_content("one\r\ntwo\rthree\n")
        return composed

    for policy in (SMTP_POLICY, DEFAULT_POLICY):
        item = outgoing.draft_from_snapshot(
            outgoing.DraftSnapshot(
                1, 1, 1, "IPM.Note", "s", "b", 1, None, "drafts", ALICE, (), tuple(files), ()
            )
        )
        new_files = compose.AttachedFiles(message(policy))
        new_files.append(list(item.attachments), 0)
        lf = new_files.as_bytes()
        assert new_files.as_bytes(crlf=True) == crlf_endings(lf), policy
        key = "smtp" if policy is SMTP_POLICY else "default"
        assert _short(lf) == GOLDEN_ATTACHED.get(key), (key, _short(lf))


def test_a_placeholders_line_in_the_body_makes_the_composer_compose_the_long_way(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The one case the composer cannot find a file's place in the skeleton exactly once: it
    composes with the files encoded in the tree, and a message written CRLF is that message made
    CRLF, with the same WARNING (no name in it)."""
    rows, previous, bcc_header = DRAFTS["text: a placeholder's line"]
    held: dict[str, Any] = {**rows, "files": FILES["three files"]}
    item = draft_of(**held)
    with caplog.at_level("WARNING", logger="pyexchangeserver.compose"):
        composed = compose.compose_crlf_from_store(
            item.folder.mailbox, item, previous=previous, bcc_header=bcc_header
        )
    assert [r.getMessage() for r in caplog.records if "composing it the long way" in r.getMessage()]
    assert composed.count(PLACEHOLDER_LINE.encode() + CRLF) == 1


@pytest.mark.usefixtures("pinned_boundaries")
def test_a_draft_is_composed_crlf_in_one_buffer_and_a_piece() -> None:
    """The message of a draft with 8 MiB of files was written with LF line ends and copied to make
    them CRLF (2.0 x the message at the peak: 1.0 for each); it is written CRLF in the one buffer
    it is, and a piece of the skeleton and of a file's lines at a time. The rows are built before
    the count."""
    files = tuple(file_row(f"p{n}.jpg", MIB) for n in range(8))
    item = draft_of("Photos attached.", files=files)
    mailbox = item.folder.mailbox
    peak, composed = traced_peak(
        lambda: compose.compose_crlf_from_store(mailbox, item, bcc_header=False)
    )
    control, again = traced_peak(
        lambda: crlf_endings(compose.compose_from_store(mailbox, item, bcc_header=False))
    )
    assert composed == again
    assert peak <= 1.1 * len(composed), f"{peak / len(composed):.2f} x the message"
    assert control >= 1.9 * len(composed), f"LF, then a CRLF copy: {control / len(composed):.2f} x"


def stored_draft(world: World, raw: bytes, *, edited: bool = True, folder: Any = None) -> int:
    """``raw`` delivered into Alice's Drafts (``edited``: its subject changed since, so that the
    send composes it from its rows); the item's id."""

    with session_scope(world.factory) as session:
        item = deliver(
            session, mailbox_of(session), raw, folder_role=SpecialFolder.DRAFTS, hooks=False
        )
        session.flush()
        item_id = item.id
    if edited:
        with session_scope(world.factory) as session:
            row = session.scalar(select(Item).where(Item.id == item_id))
            assert row is not None
            row.subject = "Edited since it was stored"
            session.flush()
    return item_id


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    made = make_world(tmp_path)
    try:
        yield made
    finally:
        made.read_engine.dispose()
        made.engine.dispose()


def first_blank_line(raw: bytes) -> int:
    ends = [e for e in (raw.find(b"\r\n\r\n"), raw.find(b"\n\n")) if e >= 0]
    first = min(ends)
    return first + (4 if raw[first] == 13 else 2)


class TestTheStoredMimeOfADraftThatIsComposed:
    """A draft composed from its rows reads the header block of the MIME it replaces and no more
    (the fields it carries over, whether it is signed, the Bcc a draft saved as MIME names): the
    snapshot of such a draft holds that block, not the megabytes behind it."""

    def snapshots(self, world: World, item_id: int) -> tuple[Any, Any, Any]:
        """(the whole snapshot, the one a send loads, the one a send reads in its transaction)."""
        from pyexchangeserver.store import Item, session_scope

        with session_scope(world.read_factory) as session:
            item = session.get(Item, item_id)
            assert item is not None
            whole = outgoing.read_draft_snapshot(session, item)
            in_transaction = outgoing.read_draft_for_send(session, item, relay_meetings=False)
        loaded = outgoing.load_draft_for_send(world.read_factory, item_id, relay_meetings=False)
        assert loaded is not None
        return whole, loaded[0], in_transaction

    def test_a_large_one_is_cut_at_its_header_block(self, world: World) -> None:
        raw = photos_message(400 * 1024, photos=3, seed=2, bcc=DAN)
        whole, loaded, in_transaction = self.snapshots(world, stored_draft(world, raw))
        assert whole.mime_blob is not None and len(whole.mime_blob) > 256 * 1024
        head = whole.mime_blob[: first_blank_line(whole.mime_blob)]
        for snapshot in (loaded, in_transaction):
            assert snapshot.mime_blob == head
            assert snapshot.files_read and snapshot.decision is not None
            assert snapshot.decision.relays is False
            # nothing else of the draft differs from the draft read whole

            assert replace(snapshot, mime_blob=whole.mime_blob, decision=None) == replace(
                whole, decision=None
            )

    def test_the_message_composed_from_a_cut_mime_is_the_one_composed_from_the_whole(
        self, world: World, pinned_boundaries: None
    ) -> None:
        """The composer carries over the fields of the previous MIME and asks whether it may
        rewrite it: both from its header block."""
        raw = photos_message(400 * 1024, photos=3, seed=2, bcc=DAN)
        whole, loaded, in_transaction = self.snapshots(world, stored_draft(world, raw))
        expected = outgoing.outgoing_mime(
            outgoing.draft_from_snapshot(whole).folder.mailbox,
            outgoing.draft_from_snapshot(whole),
            relay_meetings=False,
            crlf=True,
        )
        for snapshot in (loaded, in_transaction):
            item = outgoing.draft_from_snapshot(snapshot)
            composed = outgoing.outgoing_mime(
                item.folder.mailbox, item, relay_meetings=False, crlf=True
            )
            assert composed == expected
            assert outgoing.envelope_addresses(
                item, composed or b"", header_only=False
            ) == outgoing.envelope_addresses(
                outgoing.draft_from_snapshot(whole), expected or b"", header_only=False
            )

    def test_a_bcc_that_only_the_stored_header_names_is_still_in_the_envelope(
        self, world: World
    ) -> None:
        """A draft saved as MIME before its Bcc was kept as rows names its blind recipients in the
        stored blob's header only (the draft has no Bcc row here): the cut MIME keeps the header."""
        raw = photos_message(400 * 1024, photos=3, seed=2, bcc=DAN)
        whole, loaded, _ = self.snapshots(world, stored_draft(world, raw))
        assert not [r for r in whole.recipients if r.recipient_type == int(RecipientType.BCC)]
        for snapshot in (loaded, whole):
            item = outgoing.draft_from_snapshot(snapshot)
            composed = outgoing.outgoing_mime(
                item.folder.mailbox, item, relay_meetings=False, crlf=True
            )
            assert composed is not None and b"Bcc" not in composed.split(b"\r\n\r\n")[0]
            assert DAN in outgoing.envelope_addresses(item, composed, header_only=False)

    def test_a_draft_that_is_relayed_as_it_is_keeps_its_whole_mime(self, world: World) -> None:
        raw = photos_message(400 * 1024, photos=3, seed=2)
        item_id = stored_draft(world, raw, edited=False)
        whole, loaded, in_transaction = self.snapshots(world, item_id)
        for snapshot in (loaded, in_transaction):
            assert snapshot.mime_blob == whole.mime_blob
            assert snapshot.files_read is False
            assert snapshot.decision is not None and snapshot.decision.relays is True

    def test_a_small_one_is_kept_whole(self, world: World) -> None:
        raw = photos_message(100 * 1024, photos=2, seed=2)
        whole, loaded, in_transaction = self.snapshots(world, stored_draft(world, raw))
        assert whole.mime_blob is not None and len(whole.mime_blob) < 256 * 1024
        for snapshot in (loaded, in_transaction):
            assert snapshot.mime_blob == whole.mime_blob

    def test_a_header_block_that_is_not_read_alone_is_kept_whole(self, world: World) -> None:
        """Raw 8-bit header bytes that are not UTF-8 (a legacy mailer's names) are decoded with the
        charset of the message's text, which is in the body."""
        raw = photos_message(400 * 1024, photos=3, seed=2).replace(
            b"Subject: Photos", b"Subject: caf\xe9"
        )
        whole, loaded, in_transaction = self.snapshots(world, stored_draft(world, raw))
        assert whole.mime_blob is not None
        assert not outgoing._readable_alone(whole.mime_blob[: first_blank_line(whole.mime_blob)])
        for snapshot in (loaded, in_transaction):
            assert snapshot.mime_blob == whole.mime_blob

    def test_stored_head_only_cuts_only_what_it_may(self) -> None:
        head = b"From: a@x\r\nSubject: s\r\n\r\n"
        big = head + b"x" * (300 * 1024)
        assert outgoing.stored_head_only(big) == head
        assert outgoing.stored_head_only(head + b"x" * 100) == head + b"x" * 100  # (small)
        lf = b"From: a@x\n\nbody" + b"x" * (300 * 1024)
        assert outgoing.stored_head_only(lf) == b"From: a@x\n\n"
        mixed_ends = b"From: a@x\r\nSubject: s\n\r\n" + b"x" * (300 * 1024)
        assert outgoing.stored_head_only(mixed_ends) == mixed_ends  # (no blank line it finds)
        legacy = b"Subject: caf\xe9\r\n\r\n" + b"x" * (300 * 1024)
        assert outgoing.stored_head_only(legacy) == legacy
        utf8 = "Subject: café\r\n\r\n".encode() + b"x" * (300 * 1024)
        assert outgoing.stored_head_only(utf8) == "Subject: café\r\n\r\n".encode()
        no_blank_line = b"Subject: s\r\n" + b"x" * (300 * 1024)
        assert outgoing.stored_head_only(no_blank_line) == no_blank_line


def snapshot_with_files(*, files: int = 3) -> Any:
    item = draft_of("body", files=tuple(file_row(f"f{n}.jpg", 5_000) for n in range(files)))
    return item


def test_the_files_of_a_draft_are_let_go_of_from_the_item_and_the_snapshot() -> None:
    snapshot = outgoing.DraftSnapshot(
        1, 1, 1, "IPM.Note", "s", "b", 1, b"Subject: s\r\n\r\n", "drafts", ALICE, (),
        tuple(
            outgoing.DraftAttachment(n, f"f{n}", "image/jpeg", None, None, False, 10, b"x" * 10)
            for n in range(3)
        ),
        (),
    )  # fmt: skip
    item = outgoing.draft_from_snapshot(snapshot)
    outgoing.let_go_of_bodies(snapshot, item)
    assert snapshot.files_read is False
    assert [a.content for a in snapshot.attachments] == [None] * 3
    assert [(a.name, a.size) for a in snapshot.attachments] == [("f0", 10), ("f1", 10), ("f2", 10)]
    assert [a.content for a in item.attachments] == [None] * 3
    assert [(a.name, a.size) for a in item.attachments] == [("f0", 10), ("f1", 10), ("f2", 10)]
    # what is left is a draft with no files and no MIME: it cannot be composed from, and the header
    # block it had is not a message to relay
    assert snapshot.mime_blob is None
    left = outgoing.draft_from_snapshot(snapshot)
    with pytest.raises(RuntimeError, match="without its files"):
        outgoing.outgoing_mime(
            left.folder.mailbox, left, relay_meetings=False, files_read=snapshot.files_read
        )
    assert item.mime_blob == b"Subject: s\r\n\r\n"  # (the item keeps the block, for the envelope)


def test_the_files_of_a_draft_that_belongs_to_a_session_are_not_let_go_of(world: World) -> None:
    """Clearing the rows of a draft that is in a session would write the draft."""

    item_id = stored_draft(world, photos_message(100 * 1024, photos=2, seed=2))
    with session_scope(world.factory) as session:
        item = session.get(Item, item_id)
        assert item is not None
        snapshot = outgoing.read_draft_snapshot(session, item)
        with pytest.raises(ValueError, match="belongs to a session"):
            outgoing.let_go_of_bodies(snapshot, item)
        assert [a.content for a in item.attachments if a.content is not None]


@pytest.mark.parametrize("edited", [True, False])
@pytest.mark.parametrize("path", ["ews_senditem", "web_send"])
@big_body
async def test_a_send_lets_go_of_what_it_has_read_of_the_draft_and_of_no_more(
    path: str,
    edited: bool,
    rig_for: Callable[[str, int], Awaitable[Rig]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """EWS SendItem and the web's Send hold the draft's snapshot in the request's facts until the
    send is prepared. A draft composed from its rows is emptied of its files and of its MIME as soon
    as they are in the message (``prepare_send``'s ``spend`` hook). A draft the web relays as it is
    stored is rewritten from the skeleton of its stored MIME, and the MIME is let go of once it is
    read, before the wire message is written (the item keeps its header block, which the envelope
    reads). An EWS draft relayed as stored IS the message that is sent: nothing is spent."""
    spent: list[tuple[Any, Any, bool]] = []
    real = outgoing.let_go_of_bodies

    def watched(snapshot: Any, item: Any) -> None:
        had_files = any(a.content is not None for a in snapshot.attachments)
        had_mime = len(snapshot.mime_blob or b"")
        real(snapshot, item)
        spent.append((snapshot, item, had_files))
        assert snapshot.mime_blob is None and snapshot.files_read is False
        assert all(a.content is None for a in snapshot.attachments)
        assert all(a.content is None for a in item.attachments)
        assert len(item.mime_blob or b"") <= 16 * 1024, "the item keeps the header block alone"
        assert had_mime > 256 * 1024 or had_files, (path, edited)

    monkeypatch.setattr(outgoing, "let_go_of_bodies", watched)
    rig = await rig_for(path, 1)
    maker = make_ews_senditem if path == "ews_senditem" else make_web_send
    send = await maker(rig, edited=edited)
    spent.clear()  # (the warm-up send of the maker)
    await send.run()
    assert len(spent) == (1 if edited or path == "web_send" else 0), (path, edited)
    assert all(had_files == edited for _snapshot, _item, had_files in spent), (path, edited)


@pytest.mark.parametrize("edited", [True, False])
@big_body
async def test_nothing_else_holds_the_message_the_web_hands_to_its_finalizer(
    edited: bool,
    rig_for: Callable[[str, int], Awaitable[Rig]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stored MIME of a draft the web relays (8.1 MiB of the 3.06 x of its peak), or the message
    composed from the rows of one that was edited, is held by the list it is handed over in and by
    nothing else when the finalizer starts: not by the snapshot, nor by the item made of it, nor by
    ``prepare_send``. (A reference count of 2 is the list's and the call's.)"""
    import sys

    counts: list[int] = []
    real = drafts.finalize_held

    def watched(held: list[bytes], message_id: str, skeleton: Any, **kw: Any) -> Any:
        counts.append(sys.getrefcount(held[0]))
        return real(held, message_id, skeleton, **kw)

    monkeypatch.setattr(drafts, "finalize_held", watched)
    rig = await rig_for("web_send", 1)
    send = await make_web_send(rig, edited=edited)
    counts.clear()  # (the warm-up send of the maker)
    await send.run()
    assert counts == [2], f"references to the message: {counts}"


# --------------------------------------------------------------------------- #
# A winmail.dat: the length of its expansion, added up and not built
# --------------------------------------------------------------------------- #

#: Sizes of a file around the base64 line (57 bytes in 76 characters) and the composer's piece.
FILE_SIZES = (
    *range(0, 130),
    170,
    171,
    172,
    1823,
    1824,
    1825,
    PIECE - 1,
    PIECE,
    PIECE + 1,
    2 * PIECE + 5,
)
NAMES = (
    "report.pdf",
    "Quarterly report.pdf",
    "Zoë ü.pdf",
    "日本語 report.txt",
    "a b.pdf",
    'q"uote; semi.bin',
    "n" * 120 + ".bin",
    "",
    "x--outer-boundary.pdf",
)
KINDS = (
    "application/pdf",
    "text/plain",
    "text/html",
    "image/png",
    "message/rfc822",
    "application/octet-stream",
    "",
    "weird",
    "application/x-a; b=c",
)


def spec_of(name: str, kind: str, size: int) -> FileSpec:
    return FileSpec(name, kind, random.Random(size * 31 + len(name)).randbytes(size))


@pytest.mark.parametrize("newline", [CRLF, b"\n"])
def test_a_files_part_is_as_long_as_the_plan_says(newline: bytes) -> None:
    """The length of a file's part is arithmetic on its size: the headers of the part (built for an
    empty file: the standard library's own folding and encoding of the name and the type) and the
    base64 of the file at 57 bytes to a line, each line ended with the message's line end and the
    last one's cut off. For every size of a file from 0 to 129 bytes, around the line, around
    the composer's piece and past two of them, for names that need encoding and every kind of
    type."""

    def check(spec: FileSpec) -> None:
        where = (len(spec.content), spec.name, spec.content_type)
        built = outcome(tnefmime._file_part, spec, newline)
        planned = outcome(lambda: tnefmime._piece_length(tnefmime._file_piece(spec, newline)))
        if built[0] == "ok":
            assert planned == ("ok", len(built[1])), where
        else:
            assert planned == built, where

    for size in FILE_SIZES:  # (every size, on three names and types)
        for name, kind in ((NAMES[0], KINDS[0]), (NAMES[2], KINDS[1]), (NAMES[6], KINDS[5])):
            check(spec_of(name, kind, size))
    for name in NAMES:  # (every name and every type, on the sizes that matter)
        for kind in KINDS:
            for size in (0, 1, 56, 57, 58, 114, 171):
                check(spec_of(name, kind, size))


def outlook_plans() -> Iterator[tuple[str, bytes, list[PartPlan], BodyPlan | None]]:
    """Messages with a winmail.dat and the plans of their expansion, by name: the line ends of the
    message, the text part, one TNEF part or two (and which is replaced), the files (every size,
    name and type), a part that stays, and the body the TNEF supplied."""
    sizes = tuple(range(0, 120, 7)) + (170, 171, 1824, PIECE + 1)
    file_sets: dict[str, list[FileSpec]] = {
        "no files": [],
        "the files of the tests of expand_mime": TNEF_FILES,
        "files of every size": [spec_of("a.bin", "application/octet-stream", n) for n in sizes],
        "names that need encoding": [spec_of(n, "application/pdf", 60) for n in NAMES[:-1]],
        "every kind of type": [spec_of("f.bin", kind, 70) for kind in KINDS],
    }
    bodies: dict[str, BodyPlan | None] = {
        "no body": None,
        "a text body": BodyPlan(html=False, text="Hello é\r\nsecond line\n"),
        "an html body": BodyPlan(html=True, text="<p>Rich <b>text</b> é</p>"),
        "a long body": BodyPlan(html=False, text="a long line of words " * 2000),
    }
    for newline, ends in ((CRLF, "CRLF"), (b"\n", "LF")):
        for text in (b"hi", b""):
            for count in (1, 2):
                raw = _outlook(
                    newline=newline, text=text, tnef_count=count, epilogue=b"-- \r\nend\r\n"
                )
                for ordinal in range(count):
                    for set_name, files in file_sets.items():
                        for kept in (False, True):
                            for body_name, body in bodies.items():
                                label = (
                                    f"{ends}, text {text!r}, {count} parts, #{ordinal}, "
                                    f"{set_name}, kept {kept}, {body_name}"
                                )
                                plan = PartPlan(ordinal, TNEF_SIZE, files=files, kept=kept)
                                yield label, raw, [plan], body
    for newline, ends in ((CRLF, "CRLF"), (b"\n", "LF")):
        for with_version in (True, False):
            head = (
                b"Received: from relay.example by mx.example" + newline
                + b"X-Folded: one" + newline + b" two" + newline + b"\tthree" + newline
                + b"From: Olivia <olivia@remote.example>" + newline
                + b"Subject: just a winmail.dat" + newline
                + (b"MIME-Version: 1.0" + newline if with_version else b"")
                + b'Content-Type: application/ms-tnef; name="winmail.dat"' + newline
                + b"Content-Transfer-Encoding: base64" + newline
                + b'Content-Disposition: attachment; filename="winmail.dat"' + newline + newline
            )  # fmt: skip
            raw = head + _wrap(TNEF_PAYLOAD, newline)
            for set_name, files in file_sets.items():
                for kept in (False, True):
                    for body_name, body in bodies.items():
                        label = (
                            f"single part, {ends}, mime-version {with_version}, {set_name}, "
                            f"kept {kept}, {body_name}"
                        )
                        yield (
                            label,
                            raw,
                            [PartPlan(0, len(TNEF_PAYLOAD), files=files, kept=kept, top=True)],
                            body,
                        )
    # a TNEF nested in an inner multipart, the epilogue and a preamble
    nested = (
        b"From: a@b.example\r\nSubject: nested\r\nMIME-Version: 1.0\r\n"
        b'Content-Type: multipart/mixed; boundary="outer"\r\n\r\npreamble\r\n'
        b"--outer\r\nContent-Type: text/plain\r\n\r\nbody\r\n"
        b'--outer\r\nContent-Type: multipart/mixed; boundary="inner"\r\n\r\n'
        b"--inner\r\nContent-Type: application/ms-tnef; name=winmail.dat\r\n"
        b"Content-Transfer-Encoding: base64\r\n\r\n" + _wrap(TNEF_PAYLOAD) + b"--inner--\r\n"
        b"--outer--\r\nepilogue\r\n"
    )
    for set_name, files in file_sets.items():
        yield f"nested, {set_name}", nested, [PartPlan(0, len(TNEF_PAYLOAD), files=files)], None
        yield (
            f"nested, kept, {set_name}",
            nested,
            [PartPlan(0, len(TNEF_PAYLOAD), files=files, kept=True)],
            bodies["an html body"],
        )
    # what is refused
    outlook = _outlook(text=b"hi")
    plan = PartPlan(0, TNEF_SIZE, files=TNEF_FILES)
    yield "no plan", outlook, [], None
    yield "a part that is not the recorded one", outlook, [PartPlan(0, 5, files=TNEF_FILES)], None
    yield "an ordinal that is missing", outlook, [PartPlan(3, TNEF_SIZE, files=TNEF_FILES)], None
    yield "a single-part plan of a multipart", outlook, [
        PartPlan(0, len(TNEF_PAYLOAD), files=TNEF_FILES, top=True)
    ], None  # fmt: skip
    yield (
        "a body that holds the boundary",
        outlook,
        [plan],
        BodyPlan(False, "a\n--outer-boundary\nb"),
    )
    yield "a file name that holds the boundary", outlook, [
        PartPlan(0, TNEF_SIZE, files=[FileSpec("x--outer-boundary.pdf", "application/pdf", PDF)])
    ], None  # fmt: skip
    yield "a type with a line break in it", outlook, [
        PartPlan(0, TNEF_SIZE, files=[FileSpec("a.pdf", "application/x\r\nBcc: z", PDF)])
    ], None  # fmt: skip
    yield "two plans for one part", outlook, [plan, plan], None
    yield "two plans for two parts", _outlook(text=b"hi", tnef_count=2), [
        plan,
        PartPlan(1, TNEF_SIZE, files=TNEF_FILES[:1], kept=True),
    ], None  # fmt: skip
    # the boundary a single-part expansion chooses is derived from the message and absent from every
    # piece: a file named so that the first candidate is taken, and the second
    single = (
        b"From: a@b.example\r\nContent-Type: application/ms-tnef\r\n"
        b"Content-Transfer-Encoding: base64\r\n\r\n" + _wrap(TNEF_PAYLOAD)
    )
    candidate = "=_tnef_" + hashlib.sha1(single).hexdigest()[:20]
    for which, names in (
        ("the first candidate", [candidate]),
        ("the first and the second", [candidate, candidate + "x"]),
        ("the second", [candidate + "x"]),
    ):
        yield f"a boundary that is taken: {which}", single, [
            PartPlan(
                0,
                len(TNEF_PAYLOAD),
                files=[FileSpec(n, "application/pdf", TEXT) for n in names],
                top=True,
            )
        ], None  # fmt: skip


PLANS = list(outlook_plans())


def test_there_are_plans_of_every_kind() -> None:
    labels = [label for label, *_ in PLANS]
    assert len(labels) == len(set(labels)) and len(labels) > 500
    for part in ("single part", "nested", "kept True", "a text body", "an html body", "LF,", "#1"):
        assert any(part in label for label in labels), part


def test_the_expansion_of_a_winmail_dat_is_added_up_to_the_length_it_has() -> None:
    """``expanded_size`` is ``len(expand_mime(...))`` on every plan of the corpus, and where
    ``expand_mime`` raises, ``expanded_size`` raises the same error. ``expand_mime`` is what the old
    one was, byte for byte, on every plan: all the outcomes together are as recorded from it
    (``GOLDEN_EXPANDED``: the copy of the old ``expand_mime`` was retired)."""

    outcomes = []
    for label, raw, parts, body in PLANS:
        new = outcome(tnefmime.expand_mime, raw, parts, body)
        outcomes.append((label, new))
        size = outcome(tnefmime.expanded_size, raw, parts, body)
        if new[0] == "ok":
            assert size == ("ok", len(new[1])), label
        else:
            assert size == new, label
    assert _short(outcomes) == GOLDEN_EXPANDED, _short(outcomes)


def test_the_edits_of_a_plan_that_start_alike_are_ordered_by_what_they_write() -> None:
    """``sorted`` of the edits was a sort of ``(start, end, bytes)``: two edits of one stretch were
    put in the order of the bytes they write. Pinned for the planned replacements."""

    raw = b"0123456789"

    def edit(text: bytes) -> tuple[int, int, Any]:
        return 4, 4, tnefmime._Replacement(raw, [[text]])

    ordered = tnefmime._ordered([edit(b"b"), edit(b"a"), edit(b"c")])
    assert [r.written() for _, _, r in ordered] == [b"a", b"b", b"c"]
    assert tnefmime._length(raw, ordered) == len(raw) + 3
    with pytest.raises(tnefmime.ExpansionError, match="overlapping"):
        tnefmime._ordered(
            [(0, 6, tnefmime._Replacement(raw, [])), (5, 8, tnefmime._Replacement(raw, []))]
        )


def test_the_length_of_an_expansion_is_found_without_building_it() -> None:
    """A message of 8 MiB of photos and a winmail.dat: the expansion was three copies of the message
    (a slice of each stretch, the bytearray they were put into, and its bytes); the length is added
    up from the plan and copies nothing."""

    stream = tb.tnef(
        tb.file_attachment("report.pdf", b"%PDF-1.4 report"),
        tb.file_attachment("figures.csv", b"a,b\n1,2\n"),
    )
    raw = inbound_message(8 * MIB, winmail=True)
    parts = [
        PartPlan(
            0,
            len(stream),
            files=[
                FileSpec("report.pdf", "application/pdf", b"%PDF-1.4 report"),
                FileSpec("figures.csv", "text/csv", b"a,b\n1,2\n"),
            ],
        )
    ]
    peak, size = traced_peak(lambda: tnefmime.expanded_size(raw, parts, None))
    expanded = tnefmime.expand_mime(raw, parts, None)
    assert size == len(expanded)
    # (what is left is the parser's reading of the few kilobytes of header blocks of its parts)
    assert peak <= 0.05 * len(raw), f"{peak / len(raw):.3f} x the message"


def test_a_file_of_megabytes_in_a_winmail_dat_is_counted_and_not_built() -> None:

    big = random.Random(5).randbytes(6 * MIB)
    raw = _outlook(text=b"hi")
    parts = [PartPlan(0, TNEF_SIZE, files=[FileSpec("big.bin", "application/octet-stream", big)])]
    peak, size = traced_peak(lambda: tnefmime.expanded_size(raw, parts, None))
    expanded = tnefmime.expand_mime(raw, parts, None)
    assert size == len(expanded)
    # (the parser's reading of the header blocks, whatever the size of the file)
    assert peak <= 512 * 1024, f"{peak / len(big):.3f} x the file ({peak} bytes)"


@pytest.mark.parametrize("name", list(sc.WINMAIL_SHAPES))
def test_the_record_a_delivery_leaves_is_the_record_of_the_expansion_built(name: str) -> None:
    """The expansion record of a received note (``build_tnef_expansion``: the JSON with the length
    of the expansion in it, or why there is none) on every shape of the winmail corpus, against the
    record made by building the expansion with ``expand_mime``."""

    raw = sc.WINMAIL_SHAPES[name]()
    note = delivery.prepare_delivery(raw).received_note
    assert note is not None and note.expansion is not None, name
    rows = note.parsed.attachments
    record = compose._expansion_record(note.outcome, rows)

    def file_of(number: int) -> FileSpec | None:
        if not 0 <= number < len(rows):
            return None
        att = rows[number]
        return FileSpec(att.name, att.content_type, att.content or b"")

    parts = [
        PartPlan(
            ordinal=int(part["n"]),
            size=int(part["size"]),
            files=[spec for n in part["rows"] if (spec := file_of(n)) is not None],
            kept=bool(part.get("kept")),
            top=bool(part.get("top")),
        )
        for part in record["parts"]
    ]
    body = (
        BodyPlan(html=(note.parsed.native_body_type or 1) == 2, text=note.parsed.native_body or "")
        if record["body"]
        else None
    )
    try:
        record["size"] = len(tnefmime.expand_mime(raw, parts, body))
    except Exception as exc:  # noqa: BLE001
        assert note.expansion.value is None and note.expansion.failure == compose._why(exc), name
    else:
        assert note.expansion.value == json.dumps(record, separators=(",", ":")), name


@pytest.mark.parametrize("name", list(sc.WINMAIL_SHAPES))
def test_a_delivery_does_not_build_the_expansion_to_find_its_length(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The length of the expansion a delivery records was found by building the expansion with
    ``compose.expand_mime`` (``tests/mail/test_tnef_served.py`` injects a failing expansion there
    before this item, and now where the length is asked for, ``compose.expanded_size``). It is added
    up
    now: an ``expand_mime`` that fails is not asked, and the record is the record."""

    raw = sc.WINMAIL_SHAPES[name]()
    real = delivery.prepare_delivery(raw).received_note
    assert real is not None and real.expansion is not None, name

    def boom(*_args: object) -> bytes:
        raise RuntimeError("the expansion is not built to be counted")

    monkeypatch.setattr(compose, "expand_mime", boom)
    again = delivery.prepare_delivery(raw).received_note
    assert again is not None and again.expansion == real.expansion, name


def test_a_reply_is_threaded_and_stamped_in_one_copy_of_the_message() -> None:
    """The threading stamp and the wire message's Bcc strip and stamps, 8 MiB of photos: a copy of
    the message for each (2.0 x at the peak: the threaded copy and the wire copy), one copy now."""
    raw = photos_message(8 * MIB, bcc=DAN, stamped=False, seed=2)
    thread = (("In-Reply-To", "<s@x>"), ("References", "<s@x>"))
    peak, wire = traced_peak(
        lambda: submission._edit_for_transmission(raw, "example.com", thread=thread)
    )
    control, again = traced_peak(
        lambda: submission._edit_for_transmission(
            sendmail._thread_from_source(raw, "<s@x>"), "example.com"
        )
    )
    assert b"In-Reply-To: <s@x>" in wire and b"Bcc" not in wire[:1000]
    assert peak <= 1.1 * len(wire), f"{peak / len(wire):.2f} x the message"
    assert control >= 1.9 * len(wire), f"in two copies: {control / len(wire):.2f} x"


def test_crlf_length_and_write_crlf_are_those_of_crlf_endings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Counts and pieces for a stretch of a message made CRLF, whatever the line ends are and
    however small the pieces: the stretch begins just past a line end and ends just past one (or at
    the end)."""

    rng = random.Random(18)
    for piece in (1, 3, 7, 64):
        monkeypatch.setattr(headeredit, "_PIECE_BYTES", piece)
        for _ in range(400):
            raw = bytes(rng.choice(b"ab\r\n\r\n ") for _ in range(rng.randrange(0, 90)))
            cuts = [0] + [i + 1 for i, byte in enumerate(raw) if byte == 10] + [len(raw)]
            start, end = sorted(rng.choice(cuts) for _ in range(2))
            want = crlf_endings(raw[start:end])
            assert headeredit.crlf_length(raw, start, end) == len(want), (raw, start, end)
            out = io.BytesIO()
            headeredit.write_crlf(out, raw, start, end)
            assert out.getvalue() == want, (raw, start, end, piece)
            out = io.BytesIO()
            headeredit.write_crlf(out, raw, start)
            assert out.getvalue() == crlf_endings(raw[start:]), (raw, start, piece)


async def alive_when_the_source_is_marked(
    send: Send, world: World, monkeypatch: pytest.MonkeyPatch
) -> tuple[list[int], int]:
    """Run ``send`` and read, at every ``UPDATE item SET change_number`` (the commit of a reply or
    a forward marks the message it answers: email2:LastVerbExecuted, an UPDATE of the source's
    row), the Python memory alive above the send's start, without a collection first; and the
    largest message the send stored."""
    from sqlalchemy import event
    from sqlalchemy.engine import Engine

    live: list[int] = []
    base = 0

    def before_execute(conn: Any, cursor: Any, statement: str, *rest: Any) -> None:
        if statement.startswith("UPDATE item SET change_number"):
            live.append(tracemalloc.get_traced_memory()[0] - base)

    gc.collect()
    tracemalloc.start(1)
    try:
        base = tracemalloc.get_traced_memory()[0]
        event.listen(Engine, "before_cursor_execute", before_execute)
        try:
            await send.run()
        finally:
            event.remove(Engine, "before_cursor_execute", before_execute)
    finally:
        tracemalloc.stop()
    return live, stored_message(world)


@big_body
async def test_a_forward_lets_go_of_what_it_prepared_before_its_source_is_marked_answered(
    rig_for: Callable[[str, int], Awaitable[Rig]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The commit of a SmartForward marks the message it forwards: an UPDATE of the source's row,
    which SQLite rebuilds whole, twice the MIME of a source of megabytes in its own memory (2.0 x
    here: that is the schema's, and the blob store's). The wire message and the decoded files of its
    reading were alive meanwhile (1.79 x the message, 3.9 x together with the SQLite part: the
    path's real peak), reachable from ``prepared`` and from the request's context; the commit takes
    them out of the prepared send once the rows are stored, and what is alive when the row is
    rebuilt is the request."""
    rig = await rig_for("eas_smartforward", 8)
    send = await PATHS["eas_smartforward"][0](rig)
    live, message = await alive_when_the_source_is_marked(send, rig.world, monkeypatch)
    assert live, "the source was not marked answered"
    assert max(live) <= 0.5 * message, (
        f"{max(live) / message:.2f} x the message was alive when the source was marked "
        "(1.79 x before this change)"
    )


async def make_reply_to_a_large_message(rig: Rig) -> Send:
    """A SmartReply of 2 MiB of photos to a message with 8 MiB of photos (not the tiny note of
    ``make_eas_smartreply``)."""
    client = rig.client
    assert client is not None
    source = smartforward_source(rig.world, rig.mib * MIB, seed=41)
    raw = photos_message(2 * MIB, bcc=DAN, stamped=False, seed=2)
    url, body = _compose_request("SmartReply", raw, rig.next_id(), source=source)
    return Send(lambda: _eas_post(client, url, body), len(raw))


@big_body
async def test_a_reply_to_a_large_message_lets_go_of_what_it_prepared_before_the_source_is_marked(
    rig_for: Callable[[str, int], Awaitable[Rig]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A SmartReply pays the same SQLite cost for a source of megabytes, and held its wire message
    and the decoded files of its reading (0.65 x the largest message here) at that moment too; what
    is alive now is the client's MIME, which the request holds."""
    rig = await rig_for("eas_smartreply", 8)
    send = await make_reply_to_a_large_message(rig)
    live, message = await alive_when_the_source_is_marked(send, rig.world, monkeypatch)
    assert live, "the source was not marked answered"
    assert max(live) <= 0.5 * message, (
        f"{max(live) / message:.2f} x the largest message was alive when the source was marked "
        "(0.65 x before this change)"
    )


def drafts_with_runs() -> Iterator[tuple[int, bytes]]:
    """The web drafts of the one-reading corpus (text, HTML, HTML only, related images; files up to
    1.2 MiB; CRLF, LF and lone CR line ends) that are large enough for their attachments to be taken
    out of the parse as runs."""
    from sending.test_one_reading import web_draft_mime

    rng = random.Random(31)
    for case in range(40):
        yield case, web_draft_mime(rng, rng.choice(["text", "html", "html-only", "related"]))


def test_the_message_a_skeleton_is_the_text_of_is_the_message_it_was_taken_from() -> None:
    """A finalizer that was handed the message and let go of it rebuilds it from the skeleton if it
    must write the draft whole after all: the text with each token the lines it stands for, the
    bytes the parser was given, on every draft of the corpus."""
    seen = 0
    for case, raw in drafts_with_runs():
        skeleton = MessageReading.of(raw, keep=True).take_skeleton()
        if skeleton is None:
            continue
        assert drafts._message_of(skeleton) == raw, f"case {case}: {len(raw)} bytes"
        seen += 1
    assert seen >= 8, "the corpus has drafts with runs in it"


@pytest.mark.usefixtures("fixed_clock")
def test_a_handed_over_message_is_finalized_to_the_bytes_the_skeleton_finalizes_it_to(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``finalize_held`` is ``finalize_from_skeleton`` for a message that is given up: the same wire
    message and the same reading of it, on every draft of the corpus; the list is empty after the
    HTML way (it read the message once, for its header block) and still holds the message after the
    way that copies it with a new Message-ID (a draft with no HTML body part)."""
    seen = emptied = 0
    for case, raw in drafts_with_runs():
        skeleton = MessageReading.of(raw, keep=True).take_skeleton()
        if skeleton is None:
            continue
        random.seed(case)  # (the boundary the generator draws)
        expected = drafts.finalize_from_skeleton(raw, "<web-id@example.com>", skeleton)
        held = [raw]
        random.seed(case)
        got = drafts.finalize_held(held, "<web-id@example.com>", skeleton)
        assert got.wire == expected.wire, f"case {case}"
        assert (got.reading is None) == (expected.reading is None), f"case {case}"
        if got.reading is not None and expected.reading is not None:
            assert got.reading.parsed == expected.reading.parsed, f"case {case}"
            assert got.reading.automatic == expected.reading.automatic, f"case {case}"
        emptied += not held
        seen += 1
    assert seen >= 8 and emptied >= 5, (seen, emptied)


@pytest.mark.usefixtures("fixed_clock", "pinned_boundaries")
def test_a_draft_whose_attachments_cannot_be_put_back_is_written_whole_from_the_rebuilt_message(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The fallback that cannot happen, with the message let go of: the draft is rewritten whole
    from what the skeleton rebuilds (the bytes of the message), and is the draft finalized whole
    from its bytes."""
    from pyexchangeserver.content import headerguard

    def refuse(self: Any, written: bytes, linesep: bytes) -> bytes:
        raise headerguard.RunsError("a token was taken twice")

    seen = 0
    for case, raw in drafts_with_runs():
        skeleton = MessageReading.of(raw, keep=True).take_skeleton()
        if skeleton is None:
            continue
        expected = drafts.finalize_for_send(raw, "<web-id@example.com>")
        held = [raw]
        with monkeypatch.context() as patch:
            patch.setattr(headerguard._Runs, "fill", refuse)
            with caplog.at_level("WARNING", logger=drafts.logger.name):
                got = drafts.finalize_held(held, "<web-id@example.com>", skeleton)
        if held:  # (the way that copies the message with a new Message-ID asks nothing of the runs)
            continue
        assert got.wire == expected, f"case {case}"
        assert got.reading is None, f"case {case}"
        seen += 1
    assert seen >= 5
    assert any("rewritten whole" in record.getMessage() for record in caplog.records)
