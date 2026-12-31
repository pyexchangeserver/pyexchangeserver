"""The web's uploads are composed before the lock.

Every upload of a file to a draft, and every removal of one, rewrote the draft's whole MIME from
its rows inside the request's write transaction (``compose.refresh_mime``: every file read and
base64-encoded again), 0.25 to 0.6 s per MiB of message under SQLite's one write lock. Each upload
recomposes every file uploaded before it, so the work grows with the square of the number of
photos: the first harness pass held the lock 2.62 s for 10 MiB of photos and 5.17 s for
25 MiB, and wrote 126 MiB. The cost is accepted, not its place. Now an upload
and a removal run the three steps the web's save already runs: a read (the
answers the rows alone give, else the draft as a snapshot), a compute with no session (the new
MIME, with a large-message slot taken first) and a short write that checks again and stores the
rows and the planned MIME. These tests pin:

* with the lock probe of ``tests/support/write_lock_probe.py`` (and spies on the base64 encoder,
which the
  probe does not see, and on the composer itself), that an upload into a draft that holds four
  photos and a removal from it compose, serialize and encode nothing inside a write transaction;
* the bytes, against a verbatim copy of the functions as they were: every case of a corpus (the
  first file and the fifth, a name with non-ASCII characters, a long one, a type nobody knows, an
  HTML draft and a plain one, an inline image, a reply with threading headers, a forward that
  copied files, an invitation that keeps its MIME, a removal of the first, a
  middle and the last file, a number that is not there) leaves the same MIME, rows, change numbers
  and answer on a twin database. The boundary of a multipart message is random, so it is made a
  function of its text in these tests, and the two MIMEs are then equal byte for byte. These pass
  before the item too: they are the proof that nothing a client sees changed;
* a draft that moved between the read and the write (the page's change number is checked first,
  so it is a page that sent none): the write composes again inside its transaction, says so in one
  line with no address and no file name in it, and ends as the old code ends for the same order of
  events; a draft deleted in between answers "gone" and stores nothing;
* the refusals, each as before: a stale change number, a draft that is gone, a file over the room
  left (at the stream and at the write), nothing to attach; the ones the rows alone give are given
  without a write transaction;
* the large-message slot: taken before the compose (waiting if it must, with no write transaction
  open and nobody else held up), held while it composes, given back on every path; a plan made
  inside a transaction (``wait=False``) never waits for it;
* the lock targets: the longest write transaction of the fifth 2 MiB upload is about what storing
  its rows alone takes, and below what the old code held (it composed 10 MiB of photos under the
  lock); and the write holds no copy of the file or of the MIME in SQLite (blob I/O);
* the steps on their own: the facts and plans are plain data, the compute steps need no database,
  each call takes its turn of the per-key limit, and ``add_file`` / ``remove_file`` called without
  a plan (direct callers) still do everything in the caller's transaction.

Names the item adds are used where they are needed, so that each test fails by itself on the code
before it.
"""

from __future__ import annotations

import asyncio
import dataclasses
import email.contentmanager
import email.generator
import hashlib
import json
import logging
import mimetypes
import random
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from aiohttp import FormData
from sqlalchemy import Engine, event, select
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from pyexchangeserver import compose as compose_module
from pyexchangeserver.compose import attach_to_draft, detach_from_draft
from pyexchangeserver.delivery import deliver
from pyexchangeserver.smtp import submission
from pyexchangeserver.store import (
    Attachment,
    Folder,
    Item,
    ItemTombstone,
    Mailbox,
    SpecialFolder,
    User,
    add_attachment,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
    touch_item,
)
from pyexchangeserver.web.apps.mail import compose_routes, drafts
from pyexchangeserver.web.apps.mail.drafts import DraftData, DraftOutcome, Person
from pyexchangeserver.web.core.dbwork import DbWork
from web.conftest import make_web  # noqa: F401  (the fixture, from tests/web/conftest.py)
from web.harness import ORIGIN, WebFactory, WebHarness, dev_config
from web.mail.helpers import PNG, Mail, build_message
from write_lock_probe import LockProbe, lock_probe, sqlite_memory_available

CID = "0123456789abcdef0123456789abcdef"
FAR = "far@example.invalid"
MiB = 1024 * 1024
#: A photo that is over the probe's 256 KiB each: the probe sees the draft whole.
PHOTO = 300_000
DRAFTS_LOGGER = "pyexchangeserver.web.apps.mail.drafts"


def content_of(name: str, size: int) -> bytes:
    return random.Random(name).randbytes(size)


@pytest.fixture(autouse=True)
def _let_the_allocator_trim_run() -> Iterator[None]:
    """A draft of a megabyte or more takes a large-message slot to be composed, and the slot that
    goes back with none left schedules the allocator trim a second later, in a daemon thread
    (``malloc-trim``). Nothing here counts threads or log records, but a timer that
    outlives its test fires in the next one (a trim walks every arena of the allocator, while the
    clocks below run): this lets it fire (it is not cancelled: that would leave the keeper
    believing a trim is still scheduled). The bound is 15 s for a timer of 1 s."""
    yield
    deadline = time.monotonic() + 15
    while any(t.name == "malloc-trim" for t in threading.enumerate()):
        assert time.monotonic() < deadline, "a trim timer did not fire"
        time.sleep(0.05)


@pytest_asyncio.fixture
async def mail_web(make_web: WebFactory):  # noqa: ANN201, F811
    """``(harness, mail)``: a signed-in user (alice) with a mailbox to fill."""
    harness = await make_web()
    return harness, Mail(harness)


# --------------------------------------------------------------------------- #
# What the page posts, and what it gets
# --------------------------------------------------------------------------- #


async def post(harness, path, data=None, *, token=None):  # noqa: ANN001, ANN201
    token = token or await harness.csrf_token(harness.client)
    return await harness.client.post(
        path,
        data=data,
        headers={"Origin": ORIGIN, "X-CSRF-Token": token},
        allow_redirects=False,
    )


def form(**fields):  # noqa: ANN003, ANN201
    """What compose.js posts to save: lists become repeated fields."""
    pairs: list[tuple[str, str]] = []
    base = {"compose_id": CID, "from": "", "subject": "", "body": "<div>hi</div>"}
    base.update(fields)
    for key, value in base.items():
        if isinstance(value, list | tuple):
            pairs += [(key, v) for v in value]
        elif value is not None:
            pairs.append((key, str(value)))
    return pairs


async def save(harness: WebHarness, **fields: Any) -> dict[str, Any]:
    response = await post(harness, "/mail/compose/save", form(**fields))
    assert response.status == 200, await response.text()
    return await response.json()


def upload_form(
    mid: int,
    cn: int | None,
    name: str,
    content: bytes,
    content_type: str = "application/octet-stream",
) -> FormData:
    body = FormData(quote_fields=False)  # (a browser sends the name's own UTF-8 characters)
    body.add_field("compose_id", CID)
    body.add_field("mid", str(mid))
    if cn is not None:
        body.add_field("cn", str(cn))
    body.add_field("file", content, filename=name, content_type=content_type)
    return body


async def upload(
    harness: WebHarness,
    mid: int,
    cn: int | None,
    name: str,
    content: bytes,
    content_type: str = "application/octet-stream",
    *,
    token: str | None = None,
) -> tuple[int, dict[str, Any]]:
    """``(status, answer)`` of an upload, as the page makes it (``cn`` None: the page sent none).
    ``token``: the CSRF token, when the test fetched it before it started to watch."""
    response = await post(
        harness,
        "/mail/compose/attach",
        upload_form(mid, cn, name, content, content_type),
        token=token,
    )
    return response.status, await response.json()


async def remove(
    harness: WebHarness, mid: int, number: int, cn: int | None, *, token: str | None = None
) -> tuple[int, dict[str, Any]]:
    fields = {"mid": str(mid), "number": str(number)}
    if cn is not None:
        fields["cn"] = str(cn)
    response = await post(harness, "/mail/compose/attach/remove", fields, token=token)
    return response.status, await response.json()


async def draft_with_photos(
    harness: WebHarness, count: int, *, size: int = PHOTO, **fields: Any
) -> tuple[int, int]:
    """A saved draft that holds ``count`` photos, made through the routes: ``(mid, cn)``."""
    saved = await save(harness, to=[FAR], subject="Photos", **fields)
    mid, cn = saved["mid"], saved["cn"]
    for n in range(count):
        status, answer = await upload(
            harness, mid, cn, f"photo{n}.jpg", content_of(f"photo{n}", size), "image/jpeg"
        )
        assert status == 200, answer
        cn = answer["cn"]
    return mid, cn


def stored(mail: Mail, mid: int) -> dict[str, Any]:
    with session_scope(mail.harness.factory) as session:
        item = mail.item(session, mid)
        return {
            "cn": item.change_number,
            "size": item.size,
            "mime": bytes(item.mime_blob or b""),
            "files": sorted((a.attach_number, a.name, a.size) for a in item.attachments),
        }


async def until(condition: Callable[[], bool], what: str, limit: float = 15.0) -> None:
    deadline = time.monotonic() + limit
    while not condition():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        await asyncio.sleep(0.01)


# --------------------------------------------------------------------------- #
# The probe, and the base64 encoder it does not see
# --------------------------------------------------------------------------- #


@dataclass
class Encodes:
    """Every base64 encoding of a file the email package made: its size, and whether the thread
    that made it held a write transaction."""

    calls: list[tuple[int, bool]] = field(default_factory=list)

    def large(self, threshold: int = 200_000) -> list[tuple[int, bool]]:
        return [call for call in self.calls if call[0] >= threshold]

    def inside_a_transaction(self, threshold: int = 200_000) -> list[tuple[int, bool]]:
        return [call for call in self.large(threshold) if call[1]]


@contextmanager
def encodes_seen(probe: LockProbe) -> Iterator[Encodes]:
    """Count what ``email.contentmanager`` base64-encodes while the block runs (a file becomes the
    text of its part there), and whether a write transaction was open when it did."""
    seen = Encodes()
    real = vars(email.contentmanager)["_encode_base64"]

    def spy(data: bytes, max_line_length: int | None) -> Any:
        seen.calls.append((len(data), probe.write_transaction_open()))
        return real(data, max_line_length)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(email.contentmanager, "_encode_base64", spy)
        yield seen


@contextmanager
def composes_seen(probe: LockProbe) -> Iterator[list[bool]]:
    """Every call of ``compose.compose_from_store`` while the block runs, as whether the thread that
    made it held a write transaction. The probe sees a compose by the parses and serializations it
    makes, the spy above by the encoding of the files; this sees the composer itself, whatever it is
    made of (``refresh_mime`` calls it by its name in ``compose``)."""
    held: list[bool] = []
    real = compose_module.compose_from_store

    def spy(*args: Any, **kwargs: Any) -> bytes:
        held.append(probe.write_transaction_open())
        return real(*args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(compose_module, "compose_from_store", spy)
        yield held


# --------------------------------------------------------------------------- #
# The lock: nothing large runs while a write transaction is open
# --------------------------------------------------------------------------- #


async def test_an_upload_into_a_draft_of_four_photos_composes_nothing_inside_a_write_transaction(
    mail_web,  # noqa: ANN001
) -> None:
    """The fifth photo: the draft's MIME is composed again from five files (every one read and
    base64-encoded, the message serialized), and none of it happens while a write transaction is
    open. The transaction that stores the file and the MIME is short."""
    harness, mail = mail_web
    mid, cn = await draft_with_photos(harness, 4)
    before = stored(mail, mid)

    with lock_probe() as probe, encodes_seen(probe) as encodes, composes_seen(probe) as composes:
        status, answer = await upload(
            harness, mid, cn, "fifth.jpg", content_of("fifth", PHOTO), "image/jpeg"
        )

    assert status == 200 and [a["name"] for a in answer["attachments"]] == [
        *(f"photo{n}.jpg" for n in range(4)),
        "fifth.jpg",
    ]
    assert composes == [False], "the draft was composed once, with no write transaction open"
    probe.assert_nothing_inside_lock()
    assert encodes.inside_a_transaction() == []
    after = stored(mail, mid)
    assert after["cn"] == answer["cn"] and after["cn"] == before["cn"] + 2
    assert b"fifth.jpg" in after["mime"] and len(after["mime"]) > len(before["mime"])
    assert after["size"] == len(after["mime"])


async def test_a_removal_from_a_draft_of_four_photos_composes_nothing_inside_a_write_transaction(
    mail_web,  # noqa: ANN001
) -> None:
    harness, mail = mail_web
    mid, cn = await draft_with_photos(harness, 4)
    before = stored(mail, mid)

    with lock_probe() as probe, encodes_seen(probe) as encodes, composes_seen(probe) as composes:
        status, answer = await remove(harness, mid, 1, cn)

    assert status == 200
    assert [a["number"] for a in answer["attachments"]] == [0, 2, 3]
    assert composes == [False], "the draft was composed once, with no write transaction open"
    probe.assert_nothing_inside_lock()
    assert encodes.inside_a_transaction() == []
    after = stored(mail, mid)
    assert after["cn"] == answer["cn"] and after["cn"] == before["cn"] + 2
    assert b"photo1.jpg" not in after["mime"] and b"photo2.jpg" in after["mime"]
    assert after["size"] == len(after["mime"])


# --------------------------------------------------------------------------- #
# The steps, in their places
# --------------------------------------------------------------------------- #


def dbwork_calls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """``(method, function)`` of every call the routes make on ``DbWork`` to a function of
    ``drafts``, in order (the session check each request makes first is not one of them)."""
    seen: list[tuple[str, str]] = []

    def spied(method: str) -> Callable[..., Any]:
        real = getattr(DbWork, method)

        def spy(self: DbWork, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
            if getattr(fn, "__module__", "") == drafts.__name__:
                seen.append((method, getattr(fn, "__name__", "?")))
            return real(self, fn, *args, **kwargs)

        return spy

    for method in ("read", "compute", "settle", "write"):
        monkeypatch.setattr(DbWork, method, spied(method))
    return seen


async def test_an_upload_and_a_removal_run_their_three_steps_each_in_its_place(
    mail_web,  # noqa: ANN001
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After the stream (whose first look at the room left is the read it always made): a read on
    the read-only engine, a step with no session open that takes the large-message slot, reads the
    draft and composes (a ``settle``: the draft is read after the
    slot, and used to be read by the read), then the write."""
    harness, mail = mail_web
    mid, cn = await draft_with_photos(harness, 1)
    token = await harness.csrf_token(harness.client)  # (the page it is read from makes reads too)
    seen = dbwork_calls(monkeypatch)

    status, answer = await upload(
        harness, mid, cn, "two.jpg", content_of("two", PHOTO), token=token
    )
    assert status == 200, answer
    assert seen == [
        ("read", "attachments_room"),
        ("read", "read_upload"),
        ("settle", "plan_uploaded"),
        ("write", "add_file"),
    ]

    seen.clear()
    status, answer = await remove(harness, mid, 0, answer["cn"], token=token)
    assert status == 200, answer
    assert seen == [
        ("read", "read_removal"),
        ("settle", "plan_removed"),
        ("write", "remove_file"),
    ]


# --------------------------------------------------------------------------- #
# The bytes: the routes against the functions as they were
# --------------------------------------------------------------------------- #


def _old_add_file(
    session: Session,
    mailbox_id: int,
    mid: int,
    *,
    name: str,
    content_type: str,
    content: bytes,
    change_number: int | None,
    cap: int,
) -> DraftOutcome:
    """``drafts.add_file`` as it was before the upload steps (22a85c5): the checks, then the row
    and the draft's whole MIME composed from every row, all in the one write transaction."""
    item = drafts.find_draft(session, mailbox_id, mid)
    if item is None:
        return DraftOutcome("gone")
    if change_number is not None and item.change_number != change_number:
        return DraftOutcome("conflict", item.mid, item.change_number)
    if drafts.attachments_total(item) + len(content) > min(cap, drafts.MAX_ATTACHMENTS_BYTES):
        return DraftOutcome("invalid", item.mid, item.change_number, "The attachments are too big.")
    attach_to_draft(
        session,
        drafts._mailbox(session, mailbox_id),  # noqa: SLF001
        item,
        Attachment(
            name=drafts._file_name(name),  # noqa: SLF001
            content_type=content_type,
            is_inline=False,
            size=len(content),
            content=content,
        ),
        touch="always",
    )
    return DraftOutcome(
        "ok",
        item.mid,
        item.change_number,
        attachments=drafts._attachment_infos(item),  # noqa: SLF001
    )


def _old_remove_file(
    session: Session, mailbox_id: int, mid: int, number: int, change_number: int | None
) -> DraftOutcome:
    """``drafts.remove_file`` as it was before the upload steps (22a85c5)."""
    item = drafts.find_draft(session, mailbox_id, mid)
    if item is None:
        return DraftOutcome("gone")
    if change_number is not None and item.change_number != change_number:
        return DraftOutcome("conflict", item.mid, item.change_number)
    target = next((a for a in item.attachments if a.attach_number == number), None)
    if target is not None:
        detach_from_draft(
            session,
            drafts._mailbox(session, mailbox_id),  # noqa: SLF001
            target,
            touch="always",
        )
    return DraftOutcome(
        "ok",
        item.mid,
        item.change_number,
        attachments=drafts._attachment_infos(item),  # noqa: SLF001
    )


def answered(outcome: DraftOutcome) -> tuple[int, dict[str, Any]]:
    """The ``(status, answer)`` the page gets for ``outcome`` (the route's own words for it)."""
    response = compose_routes._answer(outcome)  # noqa: SLF001
    return response.status, json.loads(response.text or "")


def effective_type(content_type: str, name: str) -> str:
    """The type the upload route stores a file under (``post_attach``)."""
    declared = content_type.split(";", 1)[0].strip().lower()
    if compose_routes._TYPE.match(declared):  # noqa: SLF001
        return declared
    return mimetypes.guess_type(name)[0] or "application/octet-stream"


def everything(factory: sessionmaker[Session]) -> dict[str, list[Any]]:
    """Every row an upload or a removal can touch, as plain values (the clock left out): the
    items with their whole MIME (as its length and hash), recipients, files (their content as a
    hash) and properties, the tombstones, and the mailbox's counters."""
    out: dict[str, list[Any]] = {"items": [], "tombstones": [], "counters": []}
    with session_scope(factory) as session:
        roles = {f.id: f.special_role for f in session.scalars(select(Folder))}
        for item in session.scalars(select(Item).order_by(Item.id)):
            mime = bytes(item.mime_blob or b"")
            out["items"].append(
                (
                    item.mailbox_id,
                    roles[item.folder_id],
                    item.mid,
                    item.message_class,
                    item.change_number,
                    item.subject,
                    item.body,
                    item.native_body_type,
                    item.body_preview,
                    item.size,
                    item.is_read,
                    item.internet_message_id,
                    (len(mime), hashlib.sha256(mime).hexdigest()),
                    [
                        (int(r.recipient_type), r.email_address, r.display_name)
                        for r in item.recipients
                    ],
                    [
                        (
                            a.attach_number,
                            int(a.method),
                            a.name,
                            a.content_type,
                            a.content_id,
                            a.content_location,
                            a.is_inline,
                            a.size,
                            hashlib.sha256(a.content or b"").hexdigest(),
                        )
                        for a in item.attachments
                    ],
                    sorted((p.prop_key, p.prop_type, p.value_text) for p in item.properties),
                )
            )
        for tomb in session.scalars(select(ItemTombstone).order_by(ItemTombstone.id)):
            out["tombstones"].append(
                (tomb.mailbox_id, tomb.folder_fid, tomb.mid, tomb.change_number)
            )
        for mailbox in session.scalars(select(Mailbox).order_by(Mailbox.id)):
            out["counters"].append((mailbox.id, mailbox.next_object_id, mailbox.next_change_number))
    return out


def assert_same_state(a: sessionmaker[Session], b: sessionmaker[Session], when: str) -> None:
    left, right = everything(a), everything(b)
    for key in left:
        assert left[key] == right[key], (
            f"{when}: {key} differ\nweb:       {left[key]}\nreference: {right[key]}"
        )


@pytest.fixture
def fixed_boundaries(monkeypatch: pytest.MonkeyPatch) -> None:
    """The boundary of a multipart message the email package writes is random. Here it is a function
    of the text between the boundaries, so two composes of the same message are the same bytes."""

    def make(cls: Any, text: str | bytes | None = None) -> str:
        data = text if isinstance(text, bytes) else (text or "").encode("utf-8", "replace")
        return "=" * 15 + hashlib.sha256(data).hexdigest()[:24] + "=="

    monkeypatch.setattr(email.generator.Generator, "_make_boundary", classmethod(make))


class Twin:
    """The same draft in two databases. A is the web app's: the code under test, reached through
    the routes as the page reaches it. B is a reference database on which the verbatim copies of the
    old functions run. Every step is made on both, and the answers and every row must be equal."""

    def __init__(self, harness: WebHarness, mail: Mail, reference: sessionmaker[Session]) -> None:
        self.harness = harness
        self.mail = mail
        self.reference = reference
        self.mid = 0
        self.cn = 0  # the change number the page holds

    def build(self, builder: Callable[[Session, int, int], int]) -> None:
        mids = []
        for factory in (self.harness.factory, self.reference):
            with session_scope(factory) as session:
                mids.append(builder(session, self.mail.mailbox_id, self.mail.user_id))
        assert mids[0] == mids[1]
        self.mid = mids[0]
        self.cn = stored(self.mail, self.mid)["cn"]
        assert_same_state(self.harness.factory, self.reference, "the start")

    def page_cn(self, mode: str) -> int | None:
        return {"current": self.cn, "none": None, "stale": self.cn - 1}[mode]

    def _agree(self, got: tuple[int, dict[str, Any]], old: DraftOutcome, what: str) -> None:
        assert got == answered(old), f"{what}: the page's answer"
        if old.status == "ok":
            assert old.change_number is not None
            self.cn = old.change_number
        assert_same_state(self.harness.factory, self.reference, what)

    async def add(self, name: str, size: int, content_type: str, mode: str) -> None:
        content = content_of(name, size)
        cn = self.page_cn(mode)
        with session_scope(self.reference) as session:
            old = _old_add_file(
                session,
                self.mail.mailbox_id,
                self.mid,
                name=name,
                content_type=effective_type(content_type, name),
                content=content,
                change_number=cn,
                cap=self.harness.config.web_max_body_bytes,
            )
        got = await upload(self.harness, self.mid, cn, name, content, content_type)
        self._agree(got, old, f"after adding {name[:20]!r}")

    async def remove(self, number: int, mode: str, frame: str) -> None:
        cn = self.page_cn(mode)
        with session_scope(self.reference) as session:
            if frame:  # (where the text shows the picture: that goes with it, and nothing else)
                item = drafts.find_draft(session, self.mail.mailbox_id, self.mid)
                assert item is not None and item.body is not None and item.body.count(frame) == 1
                item.body = item.body.replace(frame, "")
            old = _old_remove_file(session, self.mail.mailbox_id, self.mid, number, cn)
        got = await remove(self.harness, self.mid, number, cn)
        self._agree(got, old, f"after removing {number}")

    async def run(self, step: tuple[Any, ...]) -> None:
        if step[0] == "add":
            await self.add(*step[1:])
        else:
            await self.remove(*step[1:])


@pytest_asyncio.fixture
async def twin(mail_web, tmp_path: Path, fixed_boundaries: None) -> AsyncIterator[Twin]:  # noqa: ANN001
    harness, mail = mail_web
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'reference.db'}")
    try:
        init_schema(engine)
        reference = create_session_factory(engine)
        with session_scope(reference) as session:
            created = create_user(session, mail.address, "pw")
            assert created.mailbox is not None and created.mailbox.id == mail.mailbox_id
        yield Twin(harness, mail, reference)
    finally:
        engine.dispose()


# What each draft in the corpus starts as. Every builder runs on both databases.


def _data(**changes: Any) -> DraftData:
    base = DraftData(
        compose_id=CID,
        sender="",
        to=(Person("", FAR),),
        cc=(),
        bcc=(),
        subject="Files",
        body=drafts.clean_body("<p>See the files</p>"),
    )
    return dataclasses.replace(base, **changes)


def web_draft(**changes: Any) -> Callable[[Session, int, int], int]:
    """A draft the web made (HTML), as the first save makes it."""

    def build(session: Session, mailbox_id: int, user_id: int) -> int:
        saved = drafts.save_draft(
            session, mailbox_id, user_id, _data(**changes), mid=None, change_number=None
        )
        assert saved.status == "ok" and saved.mid is not None
        return saved.mid

    return build


def delivered_draft(raw: bytes) -> Callable[[Session, int, int], int]:
    """A draft another client saved: its MIME delivered into Drafts, as EWS CreateItem
    ``SaveOnly`` makes one."""

    def build(session: Session, mailbox_id: int, user_id: int) -> int:
        mailbox = session.get(Mailbox, mailbox_id)
        assert mailbox is not None
        return deliver(session, mailbox, raw, folder_role=SpecialFolder.DRAFTS).mid

    return build


HEAD = (
    b"From: Alice <alice@example.invalid>\r\nTo: far@example.invalid\r\n"
    b"Date: Mon, 26 Oct 2026 10:00:00 +0000\r\n"
)
PLAIN = HEAD + b"Subject: A plain draft\r\nMessage-ID: <plain@t.invalid>\r\n\r\nJust text.\r\n"
HTML = (
    HEAD
    + b"Subject: An HTML draft\r\nMessage-ID: <html@t.invalid>\r\nMIME-Version: 1.0\r\n"
    + b"Content-Type: text/html; charset=utf-8\r\n\r\n<p>Hello <b>there</b></p>\r\n"
)
SIGNED = (
    HEAD
    + b"Subject: A signed draft\r\nMessage-ID: <signed@t.invalid>\r\nMIME-Version: 1.0\r\n"
    + b'Content-Type: multipart/signed; protocol="application/pkcs7-signature"; '
    + b'micalg=sha-256; boundary="sig"\r\n\r\n--sig\r\nContent-Type: text/plain\r\n\r\n'
    + b"The signed text\r\n--sig\r\nContent-Type: application/pkcs7-signature; "
    + b'name="smime.p7s"\r\nContent-Transfer-Encoding: base64\r\n\r\nAAAAAAAA\r\n--sig--\r\n'
)
ENCRYPTED = (
    HEAD
    + b"Subject: An encrypted draft\r\nMessage-ID: <encrypted@t.invalid>\r\nMIME-Version: 1.0\r\n"
    + b'Content-Type: application/pkcs7-mime; smime-type=enveloped-data; name="smime.p7m"\r\n'
    + b"Content-Transfer-Encoding: base64\r\n\r\nAAAAAAAAAAAAAAAA\r\n"
)
INVITATION = (
    HEAD
    + b"Subject: An invitation\r\nMessage-ID: <invite@t.invalid>\r\nMIME-Version: 1.0\r\n"
    + b"Content-Type: text/calendar; method=REQUEST; charset=utf-8\r\n\r\nBEGIN:VCALENDAR\r\n"
    + b"VERSION:2.0\r\nMETHOD:REQUEST\r\nBEGIN:VEVENT\r\nUID:invite@t.invalid\r\n"
    + b"DTSTAMP:20261026T100000Z\r\nDTSTART:20261102T100000Z\r\nDTEND:20261102T110000Z\r\n"
    + b"SUMMARY:An invitation\r\nORGANIZER:mailto:alice@example.invalid\r\n"
    + b"ATTENDEE:mailto:far@example.invalid\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
)
INLINE = build_message(
    sender="Alice <alice@example.invalid>",
    to=FAR,
    subject="With a picture",
    text="see the picture",
    html='<p>A picture: <img src="cid:logo"></p>',
    inline_image=("logo", PNG),
    message_id="<inline@t.invalid>",
)
ORIGINAL = build_message(
    subject="Original",
    text="the original",
    message_id="<orig@t.invalid>",
    attachments=[
        ("a.txt", "text/plain", b"AAA"),
        ("b.bin", "application/octet-stream", b"B" * 5000),
    ],
)


def forward_draft(session: Session, mailbox_id: int, user_id: int) -> int:
    """A draft made by forwarding a message with two files: it took them along."""
    mailbox = session.get(Mailbox, mailbox_id)
    assert mailbox is not None
    original = deliver(session, mailbox, ORIGINAL)
    data = _data(
        subject="Fwd: Original",
        forward_from=original.mid,
        forward_keep=(0, 1),
        source=f"104:{original.mid}",
    )
    saved = drafts.save_draft(session, mailbox_id, user_id, data, mid=None, change_number=None)
    assert saved.status == "ok" and saved.mid is not None
    return saved.mid


def add(
    name: str,
    size: int = 40_000,
    content_type: str = "application/octet-stream",
    cn: str = "current",
) -> tuple[Any, ...]:
    return ("add", name, size, content_type, cn)


def drop(number: int, cn: str = "current", frame: str = "") -> tuple[Any, ...]:
    return ("remove", number, cn, frame)


THREE = [add("a.txt", 2_000, "text/plain"), add("b.png", 3_000, "image/png"), add("c.bin", 4_000)]
LONG_NAME = "L" * 300 + ".png"
NON_ASCII = "Käse – Überraschung 照片.jpg"

#: The corpus: ``(how the draft starts, what the page does to it)``.
SCENARIOS: dict[str, tuple[Callable[[Session, int, int], int], list[tuple[Any, ...]]]] = {
    "the first file into a web draft": (web_draft(), [add("first.jpg", 40_000, "image/jpeg")]),
    "the fifth file, the draft's MIME well over the blob threshold": (
        web_draft(),
        [add(f"big{n}.jpg", PHOTO, "image/jpeg") for n in range(5)],
    ),
    "the fifth file, small ones": (web_draft(), [add(f"f{n}.txt", 1_000 + n) for n in range(5)]),
    # (four files of 40 000 bytes make a MIME of about 220 KB, five of about 275 KB: the threshold
    # for blob I/O is 256 KiB, so the fifth takes it over, the removal back under, and so on)
    "a MIME that crosses the blob I/O threshold up and down, the files all small": (
        web_draft(),
        [
            *(add(f"s{n}.bin", 40_000) for n in range(5)),
            drop(4),
            add("again.bin", 40_000),
            drop(0),
            drop(1),
        ],
    ),
    "a file with a non-ASCII name": (web_draft(), [add(NON_ASCII, 5_000, "image/jpeg")]),
    "a file with a long name": (web_draft(), [add(LONG_NAME, 5_000, "image/png"), add("b.png")]),
    "a file of a type nobody knows": (
        web_draft(),
        [
            add("blob.xyzzy", 5_000, "weird/type+x"),
            add("noext", 5_000, "not a type"),
            add("photo.jpeg", 5_000, "garbage"),
        ],
    ),
    "an HTML draft another client saved": (delivered_draft(HTML), [add("a.pdf", 5_000)]),
    "a plain draft": (delivered_draft(PLAIN), [add("a.pdf", 5_000), add("b.pdf", 5_000)]),
    "a draft that holds an inline image": (
        delivered_draft(INLINE),
        [add("a.pdf", 5_000), drop(1), drop(0, frame='<img src="cid:logo">')],
    ),
    "a reply draft with threading headers": (
        web_draft(
            subject="Re: Question",
            in_reply_to="<q@t.invalid>",
            references="<root@t.invalid> <q@t.invalid>",
            source="102:5",
        ),
        [add("a.pdf", 5_000), add("b.pdf", 5_000), drop(0)],
    ),
    "a draft made from a forward, with the original's files copied": (
        forward_draft,
        [add("c.txt", 3_000, "text/plain"), drop(0), add("d.txt", 3_000, "text/plain")],
    ),
    "an invitation another program left in Drafts keeps its MIME": (
        delivered_draft(INVITATION),
        [add("a.pdf", 5_000), drop(0)],
    ),
    "removing the first file": (web_draft(), [*THREE, drop(0)]),
    "removing a middle file": (web_draft(), [*THREE, drop(1), add("d.bin", 1_000)]),
    "removing the last file, then adding one": (
        web_draft(),
        [*THREE, drop(2), add("d.bin", 1_000)],
    ),
    "removing a number that is not there": (
        web_draft(),
        [add("a.txt", 2_000, "text/plain"), drop(99), drop(0), drop(0)],
    ),
    "removing from a draft that has no files": (web_draft(), [drop(0)]),
    "removing every file of five large ones": (
        web_draft(),
        [*(add(f"big{n}.jpg", PHOTO, "image/jpeg") for n in range(5)), drop(2), drop(0), drop(4)],
    ),
    "a page that sends no change number": (
        web_draft(),
        [
            add("a.txt", 2_000, "text/plain", "none"),
            add("b.txt", 2_000, "text/plain", "none"),
            drop(0, "none"),
        ],
    ),
    "a page whose change number is stale": (
        web_draft(),
        [
            add("a.txt", 2_000, "text/plain"),
            add("b.txt", 2_000, "text/plain", "stale"),
            drop(0, "stale"),
            drop(0),
        ],
    ),
}


@pytest.mark.parametrize("scenario", list(SCENARIOS))
async def test_the_routes_leave_the_rows_the_old_functions_left(twin: Twin, scenario: str) -> None:
    """The same steps, once through the routes and once through the old functions, one after the
    other: after every step the answer, the draft's MIME (byte for byte), the file rows, the change
    numbers and the mailbox's counters are the same. (It passes on the code before the item too.)"""
    builder, steps = SCENARIOS[scenario]
    twin.build(builder)
    for step in steps:
        await twin.run(step)


async def test_a_signed_draft_that_is_given_a_file_is_an_ordinary_message(
    mail_web,  # noqa: ANN001
) -> None:
    """The signature is of the message without the file. The draft kept the message that was signed,
    and the file that the page had listed did not go; the message is written anew from the rows
    now, with the headers it had, as when the phone changes such a draft. The signature is not
    listed as a file, and goes."""
    harness, mail = mail_web
    with session_scope(harness.factory) as session:
        mid = delivered_draft(SIGNED)(session, mail.mailbox_id, mail.user_id)
    cn = stored(mail, mid)["cn"]
    pdf = content_of("a.pdf", 5_000)

    status, answer = await upload(harness, mid, cn, "a.pdf", pdf, "application/pdf")

    assert (status, answer["cn"]) == (200, cn + 2)
    assert [(a["number"], a["name"]) for a in answer["attachments"]] == [(0, "a.pdf")]
    raw = stored(mail, mid)["mime"]
    assert b"The signed text" in raw and b"pkcs7" not in raw
    message = email.message_from_bytes(raw)
    kinds = [part.get_content_type() for part in message.walk()]
    assert kinds == ["multipart/mixed", "text/plain", "application/pdf"]
    assert [p.get_payload(decode=True) for p in message.walk() if p.get_filename()] == [pdf]
    assert (message["Message-ID"], message["Subject"], message["To"], message["Date"]) == (
        "<signed@t.invalid>",
        "A signed draft",
        "far@example.invalid",
        "Mon, 26 Oct 2026 10:00:00 +0000",
    )

    status, answer = await remove(harness, mid, 0, answer["cn"])

    assert (status, answer["cn"], answer["attachments"]) == (200, cn + 4, [])
    left = email.message_from_bytes(stored(mail, mid)["mime"])
    assert left.get_content_type() == "text/plain" and "The signed text" in left.get_payload()


async def test_an_encrypted_draft_takes_no_file_and_gives_none(
    mail_web,  # noqa: ANN001
) -> None:
    """Nothing can be written into it, or taken out of it, without the key. It kept the message as
    it was, and the page listed a file that did not go."""
    harness, mail = mail_web
    with session_scope(harness.factory) as session:
        mid = delivered_draft(ENCRYPTED)(session, mail.mailbox_id, mail.user_id)
    cn = stored(mail, mid)["cn"]
    numbers = [f[0] for f in stored(mail, mid)["files"]]
    before = everything(harness.factory)

    answers = [await upload(harness, mid, cn, "a.pdf", b"%PDF", "application/pdf")]
    answers += [await remove(harness, mid, number, cn) for number in numbers]

    assert answers == [(422, {"error": drafts.SEALED_NOTICE})] * (1 + len(numbers))
    assert everything(harness.factory) == before


# --------------------------------------------------------------------------- #
# A draft that moves between the read and the write
# --------------------------------------------------------------------------- #


def after_plan(monkeypatch: pytest.MonkeyPatch, name: str, action: Callable[[], None]) -> list[int]:
    """Run ``action`` once, right after the first ``drafts.<name>`` of the test returns: in the
    window between the compute step and the write, on the thread that composed (which holds no
    write transaction, so the action's own write goes straight through)."""
    real = getattr(drafts, name)
    calls: list[int] = []

    def hooked(*args: Any, **kwargs: Any) -> Any:
        plan = real(*args, **kwargs)
        calls.append(1)
        if len(calls) == 1:
            action()
        return plan

    monkeypatch.setattr(drafts, name, hooked)
    return calls


def saved_elsewhere(factory: sessionmaker[Session], twin: Twin) -> None:
    """Another tab saves the draft: a new subject and a new body."""
    data = _data(subject="Edited elsewhere", body=drafts.clean_body("<p>Edited in another tab</p>"))
    with session_scope(factory) as session:
        outcome = drafts.save_draft(
            session,
            twin.mail.mailbox_id,
            twin.mail.user_id,
            data,
            mid=twin.mid,
            change_number=None,
            force=True,
        )
    assert outcome.status == "ok"


def said(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if "composed again" in r.getMessage()]


async def test_a_save_that_lands_before_an_upload_without_a_change_number_writes_is_composed_again(
    twin: Twin,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The page sent no change number, so the write cannot tell it is stale; it does see that the
    draft is not the one the MIME was composed for (its change number moved), and composes it again
    from the rows it has now, inside its transaction, as every upload did. It says so once, with no
    address and no file name in the line. The result is the old code's for the same order: the
    save, then the upload."""
    caplog.set_level(logging.INFO, logger=DRAFTS_LOGGER)
    twin.build(web_draft())
    await twin.add("one.jpg", 40_000, "image/jpeg", "current")
    calls = after_plan(
        monkeypatch, "plan_upload", lambda: saved_elsewhere(twin.harness.factory, twin)
    )
    content = content_of("late.jpg", 40_000)

    status, answer = await upload(twin.harness, twin.mid, None, "late.jpg", content, "image/jpeg")

    saved_elsewhere(twin.reference, twin)
    with session_scope(twin.reference) as session:
        old = _old_add_file(
            session,
            twin.mail.mailbox_id,
            twin.mid,
            name="late.jpg",
            content_type="image/jpeg",
            content=content,
            change_number=None,
            cap=twin.harness.config.web_max_body_bytes,
        )
    assert calls == [1] and old.status == "ok"
    assert (status, answer) == answered(old)
    assert_same_state(twin.harness.factory, twin.reference, "after the upload")
    assert [a["name"] for a in answer["attachments"]] == ["one.jpg", "late.jpg"]
    lines = said(caplog)
    assert len(lines) == 1 and "upload" in lines[0] and "the draft changed" in lines[0], lines
    assert "late.jpg" not in lines[0] and "@" not in lines[0]
    stored_mime = stored(twin.mail, twin.mid)["mime"]
    assert b"Subject: Edited elsewhere" in stored_mime and b"Edited in another tab" in stored_mime
    assert b"late.jpg" in stored_mime and b"one.jpg" in stored_mime


async def test_a_save_that_lands_before_an_upload_with_a_change_number_writes_is_a_conflict(
    twin: Twin,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The page's change number is checked first at the write, as it always was: a save that
    landed after the read makes it stale, the answer is the conflict the old code gave, nothing is
    stored, and nothing is composed again."""
    caplog.set_level(logging.INFO, logger=DRAFTS_LOGGER)
    twin.build(web_draft())
    await twin.add("one.jpg", 40_000, "image/jpeg", "current")
    after_plan(monkeypatch, "plan_upload", lambda: saved_elsewhere(twin.harness.factory, twin))
    content = content_of("late.jpg", 40_000)

    got = await upload(twin.harness, twin.mid, twin.cn, "late.jpg", content, "image/jpeg")

    saved_elsewhere(twin.reference, twin)
    with session_scope(twin.reference) as session:
        old = _old_add_file(
            session,
            twin.mail.mailbox_id,
            twin.mid,
            name="late.jpg",
            content_type="image/jpeg",
            content=content,
            change_number=twin.cn,
            cap=twin.harness.config.web_max_body_bytes,
        )
    assert old.status == "conflict" and got[0] == 409 and got == answered(old)
    assert_same_state(twin.harness.factory, twin.reference, "after the refused upload")
    assert [f[1] for f in stored(twin.mail, twin.mid)["files"]] == ["one.jpg"]
    assert said(caplog) == []


async def test_a_draft_deleted_between_the_read_and_the_write_answers_gone_and_stores_nothing(
    twin: Twin,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    twin.build(web_draft())
    await twin.add("one.jpg", 40_000, "image/jpeg", "current")

    def delete(factory: sessionmaker[Session]) -> None:
        with session_scope(factory) as session:
            assert drafts.discard_draft(session, twin.mail.mailbox_id, twin.mid)

    after_plan(monkeypatch, "plan_upload", lambda: delete(twin.harness.factory))
    content = content_of("late.jpg", 40_000)

    got = await upload(twin.harness, twin.mid, twin.cn, "late.jpg", content, "image/jpeg")

    delete(twin.reference)
    with session_scope(twin.reference) as session:
        old = _old_add_file(
            session,
            twin.mail.mailbox_id,
            twin.mid,
            name="late.jpg",
            content_type="image/jpeg",
            content=content,
            change_number=twin.cn,
            cap=twin.harness.config.web_max_body_bytes,
        )
    assert old.status == "gone" and got == (410, {"gone": True}) == answered(old)
    assert_same_state(twin.harness.factory, twin.reference, "after the upload to a deleted draft")
    with session_scope(twin.harness.factory) as session:
        assert session.scalars(select(Attachment)).all() == [], "nothing was stored"


async def test_a_save_that_lands_before_a_removal_without_a_change_number_writes_is_composed_again(
    twin: Twin,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger=DRAFTS_LOGGER)
    twin.build(web_draft())
    for name in ("one.jpg", "two.jpg"):
        await twin.add(name, 40_000, "image/jpeg", "current")
    calls = after_plan(
        monkeypatch, "plan_removal", lambda: saved_elsewhere(twin.harness.factory, twin)
    )

    got = await remove(twin.harness, twin.mid, 0, None)

    saved_elsewhere(twin.reference, twin)
    with session_scope(twin.reference) as session:
        old = _old_remove_file(session, twin.mail.mailbox_id, twin.mid, 0, None)
    assert calls == [1] and old.status == "ok" and got == answered(old)
    assert_same_state(twin.harness.factory, twin.reference, "after the removal")
    lines = said(caplog)
    assert len(lines) == 1 and "removal" in lines[0] and "the draft changed" in lines[0], lines
    assert "one.jpg" not in lines[0] and "@" not in lines[0]
    mime = stored(twin.mail, twin.mid)["mime"]
    assert b"Subject: Edited elsewhere" in mime and b"one.jpg" not in mime and b"two.jpg" in mime


async def test_a_draft_deleted_between_the_read_and_the_write_of_a_removal_answers_gone(
    twin: Twin,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    twin.build(web_draft())
    for name in ("one.jpg", "two.jpg"):
        await twin.add(name, 40_000, "image/jpeg", "current")

    def delete(factory: sessionmaker[Session]) -> None:
        with session_scope(factory) as session:
            assert drafts.discard_draft(session, twin.mail.mailbox_id, twin.mid)

    after_plan(monkeypatch, "plan_removal", lambda: delete(twin.harness.factory))

    got = await remove(twin.harness, twin.mid, 0, twin.cn)

    assert got == (410, {"gone": True})
    with session_scope(twin.harness.factory) as session:
        assert session.scalars(select(Item).where(Item.mid == twin.mid)).all() == []


async def test_a_mailbox_owner_whose_address_changed_meanwhile_gets_the_mime_composed_again(
    mail_web,  # noqa: ANN001
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A draft with no originator row is composed From the owner's primary address, which is read
    from the mailbox, not from the draft: the change number does not say it moved. The plan carries
    the address it was composed with, and the write composes again when it is no longer the
    owner's."""
    harness, mail = mail_web
    caplog.set_level(logging.INFO, logger=DRAFTS_LOGGER)
    raw = (
        b"To: far@example.invalid\r\nSubject: No sender\r\nMessage-ID: <nofrom@t.invalid>\r\n"
        b"Date: Mon, 26 Oct 2026 10:00:00 +0000\r\n\r\nNo From line here.\r\n"
    )
    with session_scope(harness.factory) as session:
        mid = delivered_draft(raw)(session, mail.mailbox_id, mail.user_id)
    cn = stored(mail, mid)["cn"]

    def new_address() -> None:
        with session_scope(harness.factory) as session:
            owner = session.get(User, mail.user_id)
            assert owner is not None
            owner.primary_address = "alice.renamed@example.invalid"

    after_plan(monkeypatch, "plan_upload", new_address)

    status, answer = await upload(
        harness, mid, cn, "a.pdf", content_of("a", 5_000), "application/pdf"
    )

    assert status == 200, answer
    head = stored(mail, mid)["mime"].split(b"\r\n\r\n", 1)[0]
    assert b"From: alice.renamed@example.invalid" in head and b"From: alice@example" not in head
    lines = said(caplog)
    assert len(lines) == 1 and "owner" in lines[0] and "@" not in lines[0], lines


# --------------------------------------------------------------------------- #
# The refusals
# --------------------------------------------------------------------------- #


def writes_seen(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The name of every function a route runs in a write transaction."""
    seen: list[str] = []
    real = DbWork.write

    async def spy(self: DbWork, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        seen.append(getattr(fn, "__name__", "?"))
        return await real(self, fn, *args, **kwargs)

    monkeypatch.setattr(DbWork, "write", spy)
    return seen


async def test_what_the_rows_alone_answer_is_answered_without_a_write_transaction(
    mail_web,  # noqa: ANN001
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stale change number, a draft that is gone and a file that is not there are answered by the
    read step: nothing is composed and no write transaction is opened (a stale page used to take
    the write lock to be told so)."""
    harness, mail = mail_web
    mid, cn = await draft_with_photos(harness, 2, size=2_000)
    seen = writes_seen(monkeypatch)
    token = await harness.csrf_token(harness.client)
    composed: list[int] = []
    monkeypatch.setattr(
        drafts, "refresh_mime", lambda *a, **k: composed.append(1) or False
    )  # (anything that composes is seen; none should)

    with lock_probe() as probe:
        stale = await post(
            harness,
            "/mail/compose/attach",
            upload_form(mid, cn - 1, "x.bin", b"x" * 100),
            token=token,
        )
        stale_removal = await post(
            harness,
            "/mail/compose/attach/remove",
            {"mid": str(mid), "number": "0", "cn": str(cn - 1)},
            token=token,
        )
        missing = await post(
            harness,
            "/mail/compose/attach/remove",
            {"mid": str(mid), "number": "77", "cn": str(cn)},
            token=token,
        )
        gone = await post(
            harness,
            "/mail/compose/attach/remove",
            {"mid": "999999", "number": "0", "cn": "1"},
            token=token,
        )
        nowhere = await post(
            harness,
            "/mail/compose/attach",
            upload_form(999_999, None, "x.bin", b"x" * 100),
            token=token,
        )

    assert (stale.status, (await stale.json())["cn"]) == (409, cn)
    assert (stale_removal.status, (await stale_removal.json())["cn"]) == (409, cn)
    assert missing.status == 200 and (await missing.json())["cn"] == cn
    assert [a["number"] for a in (await missing.json())["attachments"]] == [0, 1]
    assert gone.status == 410 and nowhere.status == 410
    assert not any(name in ("add_file", "remove_file") for name in seen), seen
    assert composed == [], "nothing was composed"
    assert probe.transactions == [], "no write transaction was opened"
    assert stored(mail, mid)["cn"] == cn


async def test_a_file_over_the_room_left_is_refused_at_the_stream_and_at_the_write(
    make_web: WebFactory,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """At the stream the file is counted against the room the draft has (413, the body is not kept).
    A file that fitted then but no longer does when the write looks again (another file landed in
    between) is refused by the write as "invalid", with nothing stored."""
    harness = await make_web(config=dev_config(web_max_body_bytes=700_000))
    mail = Mail(harness)
    saved = await save(harness, to=[FAR])
    mid = saved["mid"]
    status, answer = await upload(
        harness, mid, saved["cn"], "one.bin", content_of("one", 300_000), "image/jpeg"
    )
    assert status == 200, answer

    over = await upload(harness, mid, answer["cn"], "huge.bin", content_of("huge", 450_000))
    assert over == (413, {"error": "That file is too big."})

    def a_file_lands_meanwhile() -> None:
        with session_scope(harness.factory) as session:
            landed = drafts.add_file(
                session,
                mail.mailbox_id,
                mid,
                name="landed.bin",
                content_type="application/octet-stream",
                content=content_of("landed", 300_000),
                change_number=None,
                cap=700_000,
            )
        assert landed.status == "ok"

    after_plan(monkeypatch, "plan_upload", a_file_lands_meanwhile)
    late = await upload(harness, mid, None, "late.bin", content_of("late", 300_000))

    assert late == (422, {"error": "The attachments are too big."})
    assert [f[1] for f in stored(mail, mid)["files"]] == ["one.bin", "landed.bin"]


async def test_the_refusals_before_the_stream_are_the_ones_the_page_always_had(
    mail_web,  # noqa: ANN001
) -> None:
    harness, mail = mail_web
    saved = await save(harness, to=[FAR])
    not_multipart = await post(harness, "/mail/compose/attach", {"mid": str(saved["mid"])})
    assert (not_multipart.status, await not_multipart.json()) == (
        422,
        {"error": "Nothing to attach."},
    )
    no_file = FormData()
    no_file.add_field("mid", str(saved["mid"]))
    no_file.add_field("cn", str(saved["cn"]))
    nothing = await post(harness, "/mail/compose/attach", no_file)
    assert (nothing.status, await nothing.json()) == (422, {"error": "Nothing to attach."})
    no_draft = await post(
        harness, "/mail/compose/attach", upload_form(999_999, None, "x.bin", b"x")
    )
    assert (no_draft.status, await no_draft.json()) == (410, {"gone": True})
    assert stored(mail, saved["mid"])["files"] == []


# --------------------------------------------------------------------------- #
# The large-message slot
# --------------------------------------------------------------------------- #


class SlotLog(logging.Handler):
    """What the keeper says (``submission.logger``), and a way to ask whether a message would be
    given a slot: ``large_message_slot(wait=False)`` always lets the message go on, with a slot if
    one was free and without if not, and in the second case says so."""

    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.lines: list[str] = []
        self._asked = 0

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())

    def got_a_slot(self) -> bool:
        """Whether a large message, asking from a thread of its own and not waiting, is given a
        slot (every message asks with a size of its own, so that its line can be told)."""
        self._asked += 1
        size = 31_000 + self._asked

        def ask() -> None:
            with submission.large_message_slot(size, wait=False):
                pass

        thread = threading.Thread(target=ask)
        thread.start()
        thread.join(10)
        return not any(
            line.startswith(f"a send of {size} bytes found no free large-send slot")
            for line in self.lines
        )


@pytest.fixture
def small_slots(monkeypatch: pytest.MonkeyPatch) -> Iterator[SlotLog]:
    """One slot, for messages of 30 KB and more, and a keeper of its own (nothing a test left
    parked is in the way); the wait for a slot is short, so that a failing test does not hang."""
    monkeypatch.setattr(submission, "LARGE_SEND_BYTES", 30_000)
    monkeypatch.setattr(submission, "HUGE_SEND_BYTES", 10_000_000)
    monkeypatch.setattr(submission, "MAX_LARGE_SENDS", 1)
    monkeypatch.setattr(submission, "LARGE_SEND_WAIT", 8.0)
    monkeypatch.setattr(submission, "_keeper", submission._SlotKeeper())  # noqa: SLF001
    log = SlotLog()
    level = submission.logger.level
    submission.logger.setLevel(logging.INFO)
    submission.logger.addHandler(log)
    try:
        yield log
    finally:
        submission.logger.removeHandler(log)
        submission.logger.setLevel(level)


@dataclass
class SlotWatch:
    """What a request did about its slot: each ask the keeper got that was ready to wait (the
    message's size, and whether the asking thread held a write transaction), and what happened to
    the compose (when it began, and whether the slot was held then)."""

    asks: list[tuple[int, bool]] = field(default_factory=list)
    events: list[str] = field(default_factory=list)
    held_while_composing: list[bool] = field(default_factory=list)


@contextmanager
def watching_the_slot(probe: LockProbe, small_slots: SlotLog) -> Iterator[SlotWatch]:
    """Watch the keeper and the compose for the length of the block (what is patched is put back at
    its end)."""
    watch = SlotWatch()
    keeper = submission._keeper  # noqa: SLF001
    real_take = keeper.take
    real_loop_take = keeper.take_on_the_loop
    real_refresh = drafts.refresh_mime

    def take(size: int, *, wait: bool) -> bool:
        if wait:
            watch.asks.append((size, probe.write_transaction_open()))
            watch.events.append("take")
        return real_take(size, wait=wait)

    async def take_on_the_loop(size: int) -> bool:
        # (a request waits for its slot on the event loop, before it
        # hands its work to a thread of the web's executor: the same ask, made by a coroutine)
        watch.asks.append((size, probe.write_transaction_open()))
        watch.events.append("take")
        return await real_loop_take(size)

    def refresh(mailbox: Any, item: Any) -> bool:
        watch.events.append("compose")
        watch.held_while_composing.append(not small_slots.got_a_slot())
        return real_refresh(mailbox, item)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(keeper, "take", take)
        patch.setattr(keeper, "take_on_the_loop", take_on_the_loop)
        patch.setattr(drafts, "refresh_mime", refresh)
        yield watch


async def test_a_large_upload_takes_its_slot_before_it_composes_and_never_inside_a_transaction(
    mail_web,  # noqa: ANN001
    small_slots: SlotLog,
) -> None:
    """The compose peaks at several times the files, so a message of a megabyte or more takes one of
    the large-message slots first, and gives it back when the compose is over: the slot is held
    while it composes and not while the write stores it, and no request ever waits for it inside a
    write transaction."""
    harness, mail = mail_web
    mid, cn = await draft_with_photos(harness, 1, size=40_000)

    with lock_probe() as probe, watching_the_slot(probe, small_slots) as watch:
        status, answer = await upload(harness, mid, cn, "two.bin", content_of("two", 40_000))

    assert status == 200, answer
    assert watch.events == ["take", "compose"], watch.events
    assert [in_transaction for _size, in_transaction in watch.asks] == [False]
    assert watch.asks[0][0] >= 30_000, "sized by the message"
    assert watch.held_while_composing == [True], "the slot is held while the draft is composed"
    assert small_slots.got_a_slot(), "and given back"

    with lock_probe() as probe, watching_the_slot(probe, small_slots) as watch:
        status, answer = await remove(harness, mid, 0, answer["cn"])
    assert status == 200, answer
    assert watch.events == ["take", "compose"] and watch.held_while_composing == [True]
    assert [in_transaction for _size, in_transaction in watch.asks] == [False]
    assert small_slots.got_a_slot()


async def test_the_slot_is_given_back_when_the_write_answers_a_conflict(
    mail_web,  # noqa: ANN001
    monkeypatch: pytest.MonkeyPatch,
    small_slots: SlotLog,
) -> None:
    """A save lands after the compose, so the write answers a conflict and stores nothing. The slot
    was taken for the compose and is free again."""
    harness, mail = mail_web
    mid, cn = await draft_with_photos(harness, 1, size=40_000)

    def save_elsewhere() -> None:
        with session_scope(harness.factory) as session:
            drafts.save_draft(
                session,
                mail.mailbox_id,
                mail.user_id,
                _data(subject="Elsewhere", body=drafts.clean_body("<p>Elsewhere</p>")),
                mid=mid,
                change_number=None,
                force=True,
            )

    with lock_probe() as probe, watching_the_slot(probe, small_slots) as watch:
        after_plan(monkeypatch, "plan_upload", save_elsewhere)
        status, answer = await upload(harness, mid, cn, "two.bin", content_of("two", 40_000))

    assert status == 409 and "conflict" in answer
    # (the save that lands in between composes too: its own compose follows the upload's)
    assert watch.events[:2] == ["take", "compose"] and len(watch.asks) == 1
    assert small_slots.got_a_slot(), "the slot of a refused upload was given back"
    assert [f[1] for f in stored(mail, mid)["files"]] == ["photo0.jpg"]


async def test_the_slot_is_given_back_when_the_compose_fails(
    mail_web,  # noqa: ANN001
    monkeypatch: pytest.MonkeyPatch,
    small_slots: SlotLog,
) -> None:
    harness, mail = mail_web
    mid, cn = await draft_with_photos(harness, 1, size=40_000)
    before = stored(mail, mid)
    token = await harness.csrf_token(harness.client)

    def fail(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("the compose failed (a test)")

    monkeypatch.setattr(drafts, "refresh_mime", fail)
    with lock_probe() as probe, watching_the_slot(probe, small_slots) as watch:
        failed = await post(
            harness,
            "/mail/compose/attach",
            upload_form(mid, cn, "two.bin", content_of("two", 40_000)),
            token=token,
        )
        assert failed.status == 500
        assert watch.events == ["take", "compose"], "the slot was taken, and the compose ran"
        assert small_slots.got_a_slot(), (
            "a leaked slot would keep every later large message waiting"
        )
        failed_removal = await post(
            harness,
            "/mail/compose/attach/remove",
            {"mid": str(mid), "number": "0", "cn": str(cn)},
            token=token,
        )
        assert failed_removal.status == 500
        assert watch.events == ["take", "compose"] * 2
        assert small_slots.got_a_slot()
    assert stored(mail, mid) == before, "nothing was stored"


async def test_an_upload_waits_for_its_slot_with_no_write_transaction_open(
    mail_web,  # noqa: ANN001
    small_slots: SlotLog,
) -> None:
    """Another large message holds the one slot. The upload waits for it where waiting is allowed
    (before its write transaction, in a thread of its own), and while it does another writer, at
    the production 5 s timeout, is not held up. When the slot is free the upload completes."""
    harness, mail = mail_web
    mid, cn = await draft_with_photos(harness, 1, size=40_000)
    holder = submission.LargeMessageSlot()
    assert holder.take(31_000)
    try:
        uploading = asyncio.create_task(
            upload(harness, mid, cn, "two.bin", content_of("two", 40_000))
        )
        await until(
            lambda: any("waits for a large-send slot" in line for line in small_slots.lines),
            "the upload to wait for its slot",
            limit=8.0,
        )

        def write_meanwhile() -> str:
            try:
                mail.new_folder("Written meanwhile")
            except Exception as error:  # noqa: BLE001 - what the writer met is the answer
                return f"{type(error).__name__}: {error}"
            return "done"

        assert await asyncio.to_thread(write_meanwhile) == "done"
        assert not uploading.done(), "the upload is still waiting for the slot"
    finally:
        holder.release()
    status, answer = await asyncio.wait_for(uploading, 30)
    assert status == 200, answer
    assert [a["name"] for a in answer["attachments"]] == ["photo0.jpg", "two.bin"]


async def test_a_plan_made_inside_a_transaction_never_waits_for_a_slot(
    mail_web,  # noqa: ANN001
    small_slots: SlotLog,
) -> None:
    """``wait=False``, which a caller that composes inside a write transaction passes: the plan is
    made at once, with a slot if one is free and without one if not, and says so in the log (a wait
    there would hold the database's write lock for up to ``LARGE_SEND_WAIT``)."""
    harness, mail = mail_web
    mid, cn = await draft_with_photos(harness, 1, size=40_000)
    with harness.read_factory() as session:
        facts = drafts.read_upload(
            session,
            mail.mailbox_id,
            mid,
            size=40_000,
            change_number=cn,
            cap=drafts.MAX_ATTACHMENTS_BYTES,
        )
    holder = submission.LargeMessageSlot()
    assert holder.take(31_000)
    try:
        started = time.monotonic()
        plan = drafts.plan_upload(
            facts, "two.bin", "application/octet-stream", content_of("two", 40_000), wait=False
        )
        waited = time.monotonic() - started
    finally:
        holder.release()
    assert plan.mime is not None and b"two.bin" in plan.mime
    assert waited < 4.0, "it waited for the slot (the wait here is 8 s)"
    assert any("found no free large-send slot" in line for line in small_slots.lines)
    assert not any("waits for a large-send slot" in line for line in small_slots.lines)


# --------------------------------------------------------------------------- #
# The lock targets
# --------------------------------------------------------------------------- #


def longest_hold(probe: LockProbe) -> float:
    holds = [t.held for t in probe.transactions]
    assert holds, "the probe saw no write transaction"
    return max(holds)


def store_rows_alone(
    factory: sessionmaker[Session], mailbox_id: int, mid: int, content: bytes, mime: bytes
) -> None:
    """What the old write did once it had composed: the file's row, the MIME and two change numbers,
    stored with bound parameters, with nothing composed (``mime`` was composed beforehand)."""
    with session_scope(factory) as session:
        item = drafts.find_draft(session, mailbox_id, mid)
        assert item is not None
        add_attachment(
            session,
            item,
            Attachment(
                name="fifth.jpg",
                content_type="image/jpeg",
                is_inline=False,
                size=len(content),
                content=content,
            ),
        )
        session.refresh(item, ["attachments"])
        item.mime_blob = mime
        item.size = len(mime)
        touch_item(session, item)


@contextmanager
def no_automatic_checkpoint(factory: sessionmaker[Session]) -> Iterator[None]:
    """Keep SQLite's own checkpoint out of the probes: ``wal_autocheckpoint=0`` on every connection
    the engine hands out while the block runs, and the write-ahead log emptied outside each probe's
    window by :func:`empty_the_wal`."""
    engine = factory.kw["bind"]

    def switch_off(dbapi_connection, _record, _proxy) -> None:  # noqa: ANN001
        dbapi_connection.execute("PRAGMA wal_autocheckpoint=0").close()

    event.listen(engine, "checkout", switch_off)
    try:
        yield
    finally:
        event.remove(engine, "checkout", switch_off)
        engine.dispose()  # the connections that were switched off are not kept


def empty_the_wal(factory: sessionmaker[Session]) -> None:
    """Start the next probe from an empty write-ahead log, outside its window."""
    connection = factory.kw["bind"].raw_connection()  # no transaction is open on it
    try:
        busy, _log, _done = connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    finally:
        connection.close()
    assert busy == 0, "the log could not be emptied (a reader held it)"


def restore_four(factory: sessionmaker[Session], mailbox_id: int, mid: int, mime: bytes) -> None:
    """The draft as it was before :func:`store_rows_alone`: the fifth file gone, its MIME back."""
    with session_scope(factory) as session:
        item = drafts.find_draft(session, mailbox_id, mid)
        assert item is not None
        for row in list(item.attachments):
            if row.attach_number == 4:
                session.delete(row)
        item.mime_blob = mime
        item.size = len(mime)
        touch_item(session, item)


async def test_the_fifth_upload_holds_the_write_lock_about_as_long_as_storing_its_rows(
    mail_web,  # noqa: ANN001
) -> None:
    """A draft of four photos of 2 MiB and a fifth of 2 MiB: 10 MiB of photos, the case the first
    harness pass measured at 2.62 s (target 1 s). Three rounds, each of the two things
    measured in turn (so that a busy spell of the box falls on all of them):

    * NEW: the longest write transaction of the route that uploads the fifth photo (which is then
      removed again, so that every round starts from the same draft);
    * ROWS ALONE: what the old write did once it had composed, with the MIME composed beforehand:
      the row and the MIME stored with bound parameters (:func:`store_rows_alone`), on the same
      draft, and put back;

    The structural proof that nothing is composed under the lock is the probe in the tests above;
    this is the clock. The probe's transaction ends when the commit returns, which includes the
    checkpoint SQLite makes after it has let the lock go (0.1 s and more for this much data), so
    every number here is a little more than the lock itself. That checkpoint runs at the commit
    that leaves 1000 pages or more in the write-ahead log, and the two arms do not write as much:
    the new write puts about 3500 pages in the log (blob I/O writes each page as zeros and then as
    data), storing alone about 700. So the first always paid for a checkpoint (about 0.04 s here,
    0.3 s on a CI run, where it broke the bound at 0.347 s against 0.334 s), and the second only
    when the log held 300 pages or more from before. Now neither arm has one: the automatic
    checkpoint is off for the test (:func:`no_automatic_checkpoint`) and the log is emptied outside
    each probe's window (:func:`empty_the_wal`), so both measure the write and its commit, and the
    time the lock is held.

    Margins, for a box that runs at load 5 to 13 on 2 vCPUs, where one transaction was seen to take
    twice what the next did: each number is the best of its rounds, which drops a stall that lands
    in one. The bound is relative, to a thing measured in the same minutes, and is not the
    spec's 1 s (a clock bound that a busy box could break, and the harness measures that one). The
    new write stores the MIME and the file with blob I/O (SQLite holds none of them; it writes each
    page twice, as zeros and then as data), which can cost up to half as much again as bound
    storing: it may take two and a half times what storing alone does and 0.3 s more. Measured here
    at load 8, in three runs: the new write 0.26 to 0.95 s, storing alone 0.33 to 0.96 s; and again
    once the lean composers and the settle were in (load 5 to 7, three runs): 0.20 to 0.45 s,
    0.24 to 0.49 s. (The third arm, the old function composing with the verbatim composer of
    before the lean composers, measured 1.26 to 2.50 s and then 1.04 to 1.58 s, and the write had
    to be under four fifths of it; since retired with the verbatim copy of the old composer: a
    clock comparison with a slow copy of code that is gone pins nothing the lock probe above
    does not.)"""
    harness, mail = mail_web
    photo = 2 * MiB
    cap = harness.config.web_max_body_bytes
    mid, cn = await draft_with_photos(harness, 4, size=photo)
    fifth = content_of("fifth", photo)
    four = stored(mail, mid)["mime"]
    with harness.read_factory() as session:
        facts = drafts.read_upload(
            session, mail.mailbox_id, mid, size=len(fifth), change_number=None, cap=cap
        )
    plan = drafts.plan_upload(facts, "fifth.jpg", "image/jpeg", fifth)
    del facts
    assert plan.mime is not None

    new_holds: list[float] = []
    rows_holds: list[float] = []
    with no_automatic_checkpoint(harness.factory):
        for _round in range(3):
            cn = stored(mail, mid)["cn"]
            empty_the_wal(harness.factory)
            with lock_probe() as probe:
                status, answer = await upload(harness, mid, cn, "fifth.jpg", fifth, "image/jpeg")
            assert status == 200, answer
            new_holds.append(longest_hold(probe))
            status, answer = await remove(harness, mid, 4, answer["cn"])
            assert status == 200, answer
            assert stored(mail, mid)["files"] == [(n, f"photo{n}.jpg", photo) for n in range(4)]

            empty_the_wal(harness.factory)
            with lock_probe() as probe:
                store_rows_alone(harness.factory, mail.mailbox_id, mid, fifth, plan.mime)
            rows_holds.append(longest_hold(probe))
            restore_four(harness.factory, mail.mailbox_id, mid, four)

    new, rows = min(new_holds), min(rows_holds)
    report = f"new {new_holds}, rows alone {rows_holds}"
    print(
        f"write-lock holds of the fifth 2 MiB upload (s): {report}"
    )  # (shown with -s, or on failure)
    assert new <= rows * 2.5 + 0.3, f"the write is more than storing its rows: {report}"


@pytest.mark.skipif(not sqlite_memory_available(), reason="SQLite's memory cannot be read here")
async def test_the_write_of_a_large_upload_holds_no_copy_of_the_file_or_the_mime_in_sqlite(
    mail_web,  # noqa: ANN001
) -> None:
    """SQLite copies a blob it is handed to bind (twice while the statement runs, and once more in
    the statement it keeps for the next run), in memory ``tracemalloc`` cannot see. The file and the
    MIME of a large upload go in with blob I/O, so SQLite holds none of the 2 MiB file
    nor the 10 MiB of MIME: over the whole request its memory grows by a page cache, not by the
    message (bound, it grew by two to three times the MIME). The same for the removal's MIME."""
    harness, mail = mail_web
    mid, cn = await draft_with_photos(harness, 3, size=2 * MiB)  # (the caches are warm after this)

    with lock_probe() as probe:
        status, answer = await upload(
            harness, mid, cn, "fourth.jpg", content_of("fourth", 2 * MiB), "image/jpeg"
        )
    assert status == 200, answer
    memory = probe.sqlite_memory()
    assert memory is not None and len(stored(mail, mid)["mime"]) > 10 * MiB
    print(f"SQLite's memory grew by {memory.growth / MiB:.1f} MiB over the upload")  # (-s)
    assert memory.growth < 6 * MiB, f"SQLite's memory grew by {memory.growth / MiB:.1f} MiB"

    with lock_probe() as probe:
        status, answer = await remove(harness, mid, 1, answer["cn"])
    assert status == 200, answer
    memory = probe.sqlite_memory()
    assert memory is not None and len(stored(mail, mid)["mime"]) > 7 * MiB
    print(f"SQLite's memory grew by {memory.growth / MiB:.1f} MiB over the removal")  # (-s)
    assert memory.growth < 6 * MiB, f"SQLite's memory grew by {memory.growth / MiB:.1f} MiB"


async def test_the_write_writes_the_draft_row_once_and_takes_both_change_numbers(
    mail_web,  # noqa: ANN001
) -> None:
    """``attach_to_draft`` bumped the change number twice, each by an UPDATE of the item's row
    (the first by itself, the second with the MIME): SQLite builds a row again from all of its
    columns, so the first read the draft's whole MIME into memory and wrote it out again, 2.5 times
    the MIME in memory and 0.1 to 0.2 s of the lock, for a number nothing reads. The write takes
    both numbers, as before, and updates the row once."""
    harness, mail = mail_web
    mid, cn = await draft_with_photos(harness, 1, size=5_000)
    updates: list[str] = []

    def spy(conn, cursor, statement, parameters, context, executemany) -> None:  # noqa: ANN001
        if statement.startswith("UPDATE item SET"):
            updates.append(statement)

    event.listen(harness.write_engine, "before_cursor_execute", spy)
    try:
        before = stored(mail, mid)["cn"]
        status, answer = await upload(harness, mid, cn, "two.bin", content_of("two", 5_000))
        assert status == 200, answer
        assert len(updates) == 1, updates
        status, answer = await remove(harness, mid, 0, answer["cn"])
        assert status == 200, answer
        assert len(updates) == 2, updates
    finally:
        event.remove(harness.write_engine, "before_cursor_execute", spy)

    assert stored(mail, mid)["cn"] == before + 4, "two change numbers for each of the two changes"


# --------------------------------------------------------------------------- #
# The steps on their own
# --------------------------------------------------------------------------- #


def _orm_objects_in(value: Any, path: str = "value") -> list[str]:
    """Where an ORM object is held, in plain data (dataclasses, tuples, lists, dicts)."""
    if isinstance(value, DeclarativeBase):
        return [path]
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return [
            found
            for f in dataclasses.fields(value)
            for found in _orm_objects_in(getattr(value, f.name), f"{path}.{f.name}")
        ]
    if isinstance(value, tuple | list | set | frozenset):
        return [found for n, v in enumerate(value) for found in _orm_objects_in(v, f"{path}[{n}]")]
    if isinstance(value, dict):
        return [
            found
            for k, v in value.items()
            for found in _orm_objects_in(k, f"{path}.key") + _orm_objects_in(v, f"{path}[{k!r}]")
        ]
    return []


@contextmanager
def no_database() -> Iterator[None]:
    """Nothing opens a session or a connection inside the block."""

    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("the database was touched")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Session, "__init__", refuse)
        patch.setattr(Engine, "connect", refuse)
        patch.setattr(Engine, "begin", refuse)
        yield


async def test_the_steps_are_plain_data_and_the_compute_steps_need_no_database(
    mail_web,  # noqa: ANN001
) -> None:
    """The read steps give facts of plain values (the web's executor refuses a result that holds an
    ORM object, and a snapshot kept in a session would hold a read open); the compute steps run with
    no session at all and give a plan of plain values: the change number the draft had, and its new
    MIME (None for a draft that cannot be recomposed)."""
    harness, mail = mail_web
    mid, cn = await draft_with_photos(harness, 2, size=5_000)
    content = content_of("new", 5_000)
    cap = drafts.MAX_ATTACHMENTS_BYTES

    with harness.read_factory() as session:
        facts = drafts.read_upload(
            session, mail.mailbox_id, mid, size=len(content), change_number=cn, cap=cap
        )
    assert facts.outcome is None and facts.snapshot is not None
    assert facts.snapshot.change_number == cn and len(facts.snapshot.attachments) == 2
    assert _orm_objects_in(facts) == []
    with no_database():
        plan = drafts.plan_upload(facts, "new.png", "image/png", content)
    assert isinstance(plan, drafts.AttachmentPlan) and _orm_objects_in(plan) == []
    assert plan.change_number == cn and plan.mime is not None
    assert b"new.png" in plan.mime and b"photo1.jpg" in plan.mime

    with harness.read_factory() as session:
        removal = drafts.read_removal(session, mail.mailbox_id, mid, 0, cn)
    assert removal.outcome is None and removal.snapshot is not None
    assert _orm_objects_in(removal) == []
    with no_database():
        removed = drafts.plan_removal(removal, 0)
    assert removed.change_number == cn and removed.mime is not None
    assert b"photo0.jpg" not in removed.mime and b"photo1.jpg" in removed.mime

    # a draft that cannot be recomposed keeps its MIME: the plan says so. A signed one is composed
    # as a message without the signature, and an encrypted one is not read for a plan
    with session_scope(harness.factory) as session:
        invitation, signed, encrypted = (
            delivered_draft(raw)(session, mail.mailbox_id, mail.user_id)
            for raw in (INVITATION, SIGNED, ENCRYPTED)
        )

    def read(mid: int) -> drafts.AttachmentFacts:
        with harness.read_factory() as session:
            return drafts.read_upload(
                session, mail.mailbox_id, mid, size=10, change_number=None, cap=cap
            )

    kept, unsigned = [], []
    for draft, plans in ((invitation, kept), (signed, unsigned)):
        facts = read(draft)
        assert facts.snapshot is not None
        with no_database():
            plans += [drafts.plan_upload(facts, "a.pdf", "application/pdf", b"0123456789")]
        assert plans[0].change_number == facts.snapshot.change_number
    assert kept[0].mime is None
    assert unsigned[0].mime is not None and b"pkcs7" not in unsigned[0].mime
    assert b"The signed text" in unsigned[0].mime and b"a.pdf" in unsigned[0].mime
    refused = read(encrypted)
    assert refused.snapshot is None and refused.outcome is not None
    assert (refused.outcome.status, refused.outcome.error) == ("invalid", drafts.SEALED_NOTICE)


async def test_the_read_steps_say_gone_conflict_too_big_or_not_there(
    mail_web,  # noqa: ANN001
) -> None:
    harness, mail = mail_web
    mid, cn = await draft_with_photos(harness, 2, size=5_000)
    cap = drafts.MAX_ATTACHMENTS_BYTES
    with harness.read_factory() as session:
        gone = drafts.read_upload(
            session, mail.mailbox_id, 999_999, size=1, change_number=None, cap=cap
        )
        stale = drafts.read_upload(
            session, mail.mailbox_id, mid, size=1, change_number=cn - 1, cap=cap
        )
        big = drafts.read_upload(session, mail.mailbox_id, mid, size=cap, change_number=cn, cap=cap)
        small_cap = drafts.read_upload(
            session, mail.mailbox_id, mid, size=1, change_number=cn, cap=10_000
        )
        fits = drafts.read_upload(
            session, mail.mailbox_id, mid, size=1, change_number=None, cap=cap
        )
        gone_removal = drafts.read_removal(session, mail.mailbox_id, 999_999, 0, None)
        stale_removal = drafts.read_removal(session, mail.mailbox_id, mid, 0, cn - 1)
        absent = drafts.read_removal(session, mail.mailbox_id, mid, 9, cn)
        present = drafts.read_removal(session, mail.mailbox_id, mid, 1, cn)

    assert gone.outcome == DraftOutcome("gone") and gone.snapshot is None
    assert stale.outcome == DraftOutcome("conflict", mid, cn) and stale.snapshot is None
    assert big.outcome == DraftOutcome("invalid", mid, cn, "The attachments are too big.")
    assert small_cap.outcome == DraftOutcome("invalid", mid, cn, "The attachments are too big.")
    assert fits.outcome is None and fits.snapshot is not None
    assert gone_removal.outcome == DraftOutcome("gone")
    assert stale_removal.outcome == DraftOutcome("conflict", mid, cn)
    assert absent.outcome is not None and absent.outcome.status == "ok"
    assert absent.outcome.change_number == cn and len(absent.outcome.attachments) == 2
    assert present.outcome is None and present.snapshot is not None


async def test_each_call_of_an_upload_takes_its_turn_of_the_per_key_limit(
    mail_web,  # noqa: ANN001
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An upload makes several calls (room, read, compute, write) one after the other: one is in
    flight for the browser at a time."""
    harness, mail = mail_web
    lock = threading.Lock()
    live: dict[Any, int] = {}
    peak: dict[Any, int] = {}
    real = DbWork._run  # noqa: SLF001

    def counting(self: DbWork, key: Any, call: Callable[[], Any]) -> Any:
        def measured() -> Any:
            with lock:
                live[key] = live.get(key, 0) + 1
                peak[key] = max(peak.get(key, 0), live[key])
            try:
                return call()
            finally:
                with lock:
                    live[key] -= 1

        return real(self, key, measured)

    monkeypatch.setattr(DbWork, "_run", counting)
    mid, cn = await draft_with_photos(harness, 1, size=5_000)
    peak.clear()

    status, answer = await upload(harness, mid, cn, "two.bin", content_of("two", 5_000))
    assert status == 200, answer
    status, answer = await remove(harness, mid, 0, answer["cn"])
    assert status == 200, answer
    assert max(peak.values()) == 1, peak


async def test_add_file_and_remove_file_without_a_plan_do_everything_in_the_callers_transaction(
    twin: Twin,
) -> None:
    """Direct callers (the parity tests, scripts) pass a session and no plan: the checks, the rows
    and the MIME composed from them, all inside their transaction, leave what the old functions
    left, and answer the same."""
    twin.build(web_draft())
    cap = twin.harness.config.web_max_body_bytes
    mailbox_id = twin.mail.mailbox_id
    for name, size, content_type in (
        ("a.txt", 3_000, "text/plain"),
        ("b.jpg", PHOTO, "image/jpeg"),
        ("c.png", 3_000, "image/png"),
    ):
        content = content_of(name, size)
        with session_scope(twin.harness.factory) as session:
            new = drafts.add_file(
                session,
                mailbox_id,
                twin.mid,
                name=name,
                content_type=content_type,
                content=content,
                change_number=None,
                cap=cap,
            )
        with session_scope(twin.reference) as session:
            old = _old_add_file(
                session,
                mailbox_id,
                twin.mid,
                name=name,
                content_type=content_type,
                content=content,
                change_number=None,
                cap=cap,
            )
        assert new == old and new.status == "ok"
        assert_same_state(twin.harness.factory, twin.reference, f"after adding {name}")
    for number in (1, 5, 0):
        with session_scope(twin.harness.factory) as session:
            new = drafts.remove_file(session, mailbox_id, twin.mid, number, None)
        with session_scope(twin.reference) as session:
            old = _old_remove_file(session, mailbox_id, twin.mid, number, None)
        assert new == old and new.status == "ok"
        assert_same_state(twin.harness.factory, twin.reference, f"after removing {number}")
