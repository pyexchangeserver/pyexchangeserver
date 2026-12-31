"""The web compose's save and Send do their expensive work before their
write transactions.

An autosave rewrote the draft's whole MIME from its rows inside the request's write transaction
(``compose.refresh_mime``: every file base64-encoded again), and Send did that and then the rest
there too: the check of the stored MIME against the rows, the identity gate, the plain-text part,
the envelope, the wire copy and its reading. Every other
writer waited, and gave up at its 5 s busy timeout. Now each is a read (a plain snapshot, through
the read-only engine), a compute (no session at all) and a short write that checks what the
compute step assumed. These tests pin, with the lock probe of
``tests/support/write_lock_probe.py``:

* that no large parse, serialization or decode runs inside a write transaction of the autosave, of
  the Send (an edit of the subject not autosaved yet, a local and a remote recipient, a blind one),
  and of a forward's first save that copies the original's files;
* that other writers are not held up by a Send whose preparation is slow on purpose;
* the races, each with the answer the single transaction gave: Send pressed twice at once (one
  mail, the other answer is "already", and the message is prepared once), the commit looking for
  the Sent copy before anything else, the draft edited in another tab between the save and the
  commit (what is sent is what the draft holds at commit), the caller's addresses changed in
  between, the draft deleted in between (410, as for a draft deleted before), a late edit the
  posted change number does not catch, a sender gone before the write, and a plan for a new draft
  that is not the draft delivery made (each of these composes or prepares again inside the
  transaction, and says so in the log);
* the large-message slot: held from before the compute to after the commit, given back when the
  request fails, never waited for inside a transaction (a rule forward the commit's local delivery
  records, which the web composes right after its commit, included), and
  the handle itself (taken on one thread, released on another, released while it waits, the
  committing thread counted as inside);
* that the answers and the rows are the old code's: the same requests, once through the routes and
  once through a copy of the functions as they were before this item, leave the same rows (it
  passes before the item too: the proof that nothing a client sees changed);
* the steps on their own: the facts and plans are plain data, the compute steps need no database,
  the in-line ``save_draft`` / ``send_draft`` that direct callers use answer as they did, and each
  call a route makes takes its turn of the per-key in-flight limit.

Names the item adds are used where they are needed, so that each test fails by itself on the code
before it.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import logging
import random
import re
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from aiohttp import FormData
from sqlalchemy import Engine, select
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from pyexchangeserver import outgoing
from pyexchangeserver.compose import compose_from_store
from pyexchangeserver.config import Config
from pyexchangeserver.content.headerguard import DEFAULT_LIMITS
from pyexchangeserver.content.mime import parse_message
from pyexchangeserver.delivery import deliver
from pyexchangeserver.replystate import LAST_VERB_TIME_KEY, record_verb
from pyexchangeserver.smtp import submission
from pyexchangeserver.smtp.submission import enforce_send_identity
from pyexchangeserver.store import (
    Folder,
    InboxRule,
    Item,
    ItemTombstone,
    Mailbox,
    OutboundMessage,
    SpecialFolder,
    User,
    add_alias,
    create_db_engine,
    create_session_factory,
    create_user,
    delete_item,
    init_schema,
    remove_alias,
    session_scope,
    touch_item,
    user_by_address,
)
from pyexchangeserver.store.service import folder_by_role
from pyexchangeserver.web.apps.mail import compose_routes, drafts
from pyexchangeserver.web.apps.mail.actions_routes import parse_id, parse_mids
from pyexchangeserver.web.apps.mail.drafts import DraftData, Person
from pyexchangeserver.web.core.dbwork import DbWork
from pyexchangeserver.web.core.textinput import parse_uint, strip_xml_illegal
from write_lock_probe import lock_probe, slow_first_large_parse

from ..harness import ORIGIN, WebHarness
from .helpers import Mail, build_message, mids_in

CID = "0123456789abcdef0123456789abcdef"
OTHER_CID = "fedcba9876543210fedcba9876543210"
BOB = "bob@example.invalid"
FAR = "far@example.invalid"
BLIND = "blind@example.invalid"
ALIAS = "sales@example.invalid"
DRAFTS_LOGGER = "pyexchangeserver.web.apps.mail.drafts"

#: Two files that are over the probe's 256 KiB each, and together just over 1 MiB once base64 has
#: added a third: a draft the large-message slot sizes and the probe sees whole.
FILES = (("one.bin", 520_000), ("two.bin", 520_000))


def _content(name: str, size: int) -> bytes:
    return random.Random(name).randbytes(size)


async def post(harness, path, data=None, *, client=None, **headers):  # noqa: ANN001, ANN201
    client = client or harness.client
    token = await harness.csrf_token(client)
    return await client.post(
        path,
        data=data,
        headers={"Origin": ORIGIN, "X-CSRF-Token": token, **headers},
        allow_redirects=False,
    )


def form(**fields):  # noqa: ANN003, ANN201
    """What compose.js posts: lists become repeated fields."""
    pairs: list[tuple[str, str]] = []
    base = {"compose_id": CID, "from": "", "subject": "", "body": "<div>hi</div>"}
    base.update(fields)
    for key, value in base.items():
        if isinstance(value, list | tuple):
            pairs += [(key, v) for v in value]
        elif value is not None:
            pairs.append((key, str(value)))
    return pairs


async def upload(harness, mid, cn, name, content):  # noqa: ANN001, ANN201
    token = await harness.csrf_token(harness.client)
    body = FormData()
    body.add_field("compose_id", CID)
    body.add_field("mid", str(mid))
    body.add_field("cn", str(cn))
    body.add_field("file", content, filename=name, content_type="application/octet-stream")
    response = await harness.client.post(
        "/mail/compose/attach", data=body, headers={"Origin": ORIGIN, "X-CSRF-Token": token}
    )
    assert response.status == 200, await response.text()
    return await response.json()


async def draft_with_files(harness, *, files=FILES, **fields):  # noqa: ANN001, ANN003, ANN201
    """A saved draft with files, made through the routes: ``(mid, cn)``."""
    saved = await (await post(harness, "/mail/compose/save", form(**fields))).json()
    mid, cn = saved["mid"], saved["cn"]
    for name, size in files:
        cn = (await upload(harness, mid, cn, name, _content(name, size)))["cn"]
    return mid, cn


def stored(mail: Mail, mid: int) -> dict[str, Any]:
    with session_scope(mail.harness.factory) as session:
        item = mail.item(session, mid)
        return {
            "cn": item.change_number,
            "subject": item.subject,
            "mime": bytes(item.mime_blob or b""),
            "files": sorted(a.name for a in item.attachments),
        }


def unboundaried(mime: bytes) -> bytes:
    """``mime`` without the random boundary the email package gives each multipart message it writes
    (two composes of the same draft differ in nothing else)."""
    return re.sub(rb"={5,}\d+==", b"=====<boundary>==", mime)


def composed_from_rows(mail: Mail, mid: int, *, previous: bytes) -> bytes:
    """What the old ``refresh_mime`` wrote for the draft as it is now: its rows composed over the
    MIME it held before the edit (boundary aside)."""
    with session_scope(mail.harness.factory) as session:
        item = mail.item(session, mid)
        return unboundaried(
            compose_from_store(item.folder.mailbox, item, previous=previous, bcc_header=False)
        )


def first_mime(mail: Mail, *, to: list[str], subject: str, body: str) -> bytes:
    """The small MIME a new web draft is first made of (``drafts._raw_draft``)."""
    data = DraftData(
        compose_id=CID,
        sender="",
        to=tuple(Person("", a) for a in to),
        cc=(),
        bcc=(),
        subject=subject,
        body=drafts.clean_body(body),
    )
    with session_scope(mail.harness.factory) as session:
        identity = drafts._identity_for(drafts.identities(session, mail.user_id), "")  # noqa: SLF001
        message_id = drafts.web_message_id(CID, drafts.primary_domain(session, mail.mailbox_id))
    return drafts._raw_draft(identity, data, message_id)  # noqa: SLF001


def sent_copies(harness: WebHarness) -> list[dict[str, Any]]:
    with session_scope(harness.factory) as session:
        return [
            {
                "subject": i.subject,
                "files": sorted(a.name for a in i.attachments),
                "blind": sorted(r.email_address for r in i.recipients if r.recipient_type == 3),
                "mime": bytes(i.mime_blob or b""),
            }
            for i in session.scalars(
                select(Item)
                .join(Folder, Folder.id == Item.folder_id)
                .where(Folder.special_role == SpecialFolder.SENT.value)
                .order_by(Item.id)
            )
        ]


def queued(harness: WebHarness) -> list[tuple[str, list[str], bytes]]:
    with session_scope(harness.factory) as session:
        return [
            (row.envelope_from, sorted(json.loads(row.envelope_to)), bytes(row.mime_blob))
            for row in session.scalars(select(OutboundMessage).order_by(OutboundMessage.id))
        ]


def received(harness: WebHarness, address: str) -> list[tuple[str, list[str]]]:
    """``(subject, file names)`` of every message in the Inbox of the user with ``address``."""
    with session_scope(harness.factory) as session:
        user = user_by_address(session, address)
        assert user is not None and user.mailbox is not None
        inbox = folder_by_role(session, user.mailbox.id, SpecialFolder.INBOX)
        assert inbox is not None
        return [
            (i.subject, sorted(a.name for a in i.attachments))
            for i in session.scalars(select(Item).where(Item.folder_id == inbox.id))
        ]


async def until(condition: Callable[[], bool], what: str, limit: float = 15.0) -> None:
    deadline = time.monotonic() + limit
    while not condition():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        await asyncio.sleep(0.01)


def after_first_prepare(monkeypatch: pytest.MonkeyPatch, action: Callable[[], None]) -> list[int]:
    """Run ``action`` once, right after the first ``outgoing.prepare_send`` of the test returns:
    in the window between a Send's preparation and its commit, on the thread that prepared. (Inside
    a write transaction the action's own write would wait for the lock, which is the point.)"""
    real = outgoing.prepare_send
    calls: list[int] = []

    def hooked(*args: Any, **kwargs: Any) -> Any:
        prepared = real(*args, **kwargs)
        calls.append(1)
        if len(calls) == 1:
            action()
        return prepared

    monkeypatch.setattr(outgoing, "prepare_send", hooked)
    return calls


def commits_seen(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The answer of every commit of a web Send (none on code that has no such step)."""
    statuses: list[str] = []
    real = getattr(drafts, "commit_web_send", None)
    if real is not None:

        def spy(*args: Any, **kwargs: Any) -> Any:
            outcome = real(*args, **kwargs)
            statuses.append(outcome.status)
            return outcome

        monkeypatch.setattr(drafts, "commit_web_send", spy)
    return statuses


def edit_elsewhere(mail: Mail, mid: int) -> None:
    """Another tab saves the draft: a new subject and body, and one recipient."""
    data = DraftData(
        compose_id=CID,
        sender="",
        to=(Person("", FAR),),
        cc=(),
        bcc=(),
        subject="Edited elsewhere",
        body=drafts.clean_body("<p>Edited in another tab</p>"),
    )
    with session_scope(mail.harness.factory) as session:
        outcome = drafts.save_draft(
            session, mail.mailbox_id, mail.user_id, data, mid=mid, change_number=None, force=True
        )
    assert outcome.status == "ok"


# --------------------------------------------------------------------------- #
# The lock: nothing large runs while a write transaction is open
# --------------------------------------------------------------------------- #


async def test_a_web_send_does_nothing_large_inside_a_write_transaction(mail_web) -> None:  # noqa: ANN001
    """Send of a draft with ~1 MiB of files (uploaded first, outside the probe), to a local and a
    remote recipient and a blind one, after an edit of the subject that was not autosaved yet:
    the save it makes first (the MIME composed again from the rows), the check of the stored MIME
    against them, the identity gate, the plain-text part, the envelope and the wire copy with its
    reading all run with no write transaction open."""
    harness, mail = mail_web
    harness.add_user(BOB)
    people = {"to": [BOB, FAR], "bcc": [BLIND]}
    mid, cn = await draft_with_files(harness, subject="Photos", **people)

    with lock_probe() as probe:
        sent = await post(
            harness, "/mail/compose/send", form(mid=mid, cn=cn, subject="Photos (edited)", **people)
        )
        answer = await sent.json()

    assert sent.status == 200 and answer == {"ok": True, "sent": True}
    assert probe.whole_parses() and probe.serializations(), "the probe saw the work being done"
    probe.assert_nothing_inside_lock()

    (copy,) = sent_copies(harness)
    assert copy["subject"] == "Photos (edited)" and copy["files"] == ["one.bin", "two.bin"]
    assert copy["blind"] == [BLIND] and BLIND.encode() not in copy["mime"]
    (outbound,) = queued(harness)
    assert outbound[0] == mail.address and outbound[1] == [BLIND, FAR]
    assert received(harness, BOB) == [("Photos (edited)", ["one.bin", "two.bin"])]
    assert mids_in(mail, SpecialFolder.DRAFTS) == []


async def test_an_autosave_does_nothing_large_inside_a_write_transaction(mail_web) -> None:  # noqa: ANN001
    """An autosave of a draft that holds ~1 MiB of files, after a body edit: the draft's MIME is
    composed again before the write transaction opens, and is what the old in-transaction
    ``refresh_mime`` wrote (the draft's rows composed over the MIME it held before)."""
    harness, mail = mail_web
    mid, cn = await draft_with_files(harness, to=[FAR], subject="Files", bcc=[BLIND])
    before = stored(mail, mid)

    with lock_probe() as probe:
        saved = await post(
            harness,
            "/mail/compose/save",
            form(mid=mid, cn=cn, to=[FAR], bcc=[BLIND], subject="Files", body="<p>A new body</p>"),
        )
        answer = await saved.json()

    assert saved.status == 200 and answer["ok"] and answer["cn"] > cn
    assert [a["name"] for a in answer["attachments"]] == ["one.bin", "two.bin"]
    assert probe.serializations(), "the MIME was composed while the probe watched"
    probe.assert_nothing_inside_lock()

    after = stored(mail, mid)
    assert after["cn"] == answer["cn"] and b"A new body" in after["mime"]
    assert unboundaried(after["mime"]) == composed_from_rows(mail, mid, previous=before["mime"])
    assert after["files"] == ["one.bin", "two.bin"]


async def test_a_forward_that_copies_files_composes_them_before_its_write_transaction(
    mail_web,  # noqa: ANN001
) -> None:
    """The first save of a forward takes the original's files along, and composes the draft's MIME
    with them: the one first save that is not small. It is what the in-transaction
    ``refresh_mime`` made (the rows delivery stored, composed over the first MIME)."""
    harness, mail = mail_web
    original = mail.deliver(
        subject="Photos",
        text="see",
        attachments=[
            (name, "application/octet-stream", _content(name, size)) for name, size in FILES
        ],
    )
    with lock_probe() as probe:
        saved = await post(
            harness,
            "/mail/compose/save",
            form(
                to=[FAR],
                bcc=[BLIND],
                subject="Fwd: Photos",
                forward=original,
                forward_keep="0,1",
                source=f"104:{original}",
            ),
        )
        answer = await saved.json()

    assert saved.status == 200
    assert [a["name"] for a in answer["attachments"]] == ["one.bin", "two.bin"]
    assert probe.serializations(), "the MIME was composed while the probe watched"
    probe.assert_nothing_inside_lock()

    first = first_mime(mail, to=[FAR], subject="Fwd: Photos", body="<div>hi</div>")
    assert unboundaried(stored(mail, answer["mid"])["mime"]) == composed_from_rows(
        mail, answer["mid"], previous=first
    )


async def test_other_writers_are_not_held_up_by_a_send_whose_preparation_is_slow(
    mail_web,  # noqa: ANN001
) -> None:
    """The first large whole-message parse of the Send sleeps for longer than the 5 s busy timeout.
    Inside the lock that held every other writer up until it gave up; outside it, nobody notices:
    another session's save and a direct write to the store (both at the production 5 s timeout)
    go through while it sleeps, and the Send itself still completes."""
    harness, mail = mail_web
    carols = harness.browser(harness.add_user("carol@example.invalid"))
    people = {"to": [FAR]}
    mid, cn = await draft_with_files(harness, subject="Photos", **people)
    release = threading.Event()
    outcome: dict[str, Any] = {}

    def sleep_until_released(seconds: float) -> None:
        release.wait(seconds)

    try:
        with slow_first_large_parse(12.0, sleep=sleep_until_released) as slow:
            sending = asyncio.create_task(
                post(
                    harness,
                    "/mail/compose/send",
                    form(mid=mid, cn=cn, subject="Photos (edited)", **people),
                )
            )
            await until(lambda: slow.fired, "the preparation to be under way")
            began = time.monotonic()
            saved = await post(
                harness,
                "/mail/compose/save",
                form(compose_id=OTHER_CID, to=[FAR], subject="Carol's draft"),
                client=carols,
            )
            outcome["second session's save"] = saved.status

            def direct_write() -> str:
                try:
                    mail.new_folder("Written meanwhile")
                except Exception as error:  # noqa: BLE001 - what the writer met is the answer
                    return f"{type(error).__name__}: {error}"
                return "done"

            outcome["direct write"] = await asyncio.to_thread(direct_write)
            outcome["took"] = time.monotonic() - began
            release.set()
            outcome["send"] = (await sending).status
    finally:
        release.set()

    assert outcome["second session's save"] == 200, outcome
    assert outcome["direct write"] == "done", outcome
    assert outcome["took"] < 4.0, outcome
    assert outcome["send"] == 200, outcome
    assert [c["subject"] for c in sent_copies(harness)] == ["Photos (edited)"]


# --------------------------------------------------------------------------- #
# The races
# --------------------------------------------------------------------------- #


def sends_seen(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The answer of every Send the compose routes make (none on code that has no such step)."""
    from pyexchangeserver.web.apps.mail.compose_routes import ComposeRoutes

    statuses: list[str] = []
    real = getattr(ComposeRoutes, "_send", None)
    if real is not None:

        async def spy(self: Any, *args: Any, **kwargs: Any) -> Any:
            outcome = await real(self, *args, **kwargs)
            statuses.append(outcome.status)
            return outcome

        monkeypatch.setattr(ComposeRoutes, "_send", spy)
    return statuses


async def test_send_pressed_twice_at_once_mails_once_and_the_other_answer_is_already(
    mail_web,  # noqa: ANN001
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A second press of the same Send (a retry after a lost answer, a second tab) arrives while
    the first is still being prepared. Both carry the form of the draft as the page last knew it
    plus an edit of the subject the first one's save stores: the second must not find the draft
    changed by it (a conflict), nor prepare the message again. It waits its turn, finds the Sent
    copy and answers "already"; the page gets the same answer both times."""
    harness, mail = mail_web
    harness.add_user(BOB)
    people = {"to": [BOB, FAR]}
    mid, cn = await draft_with_files(harness, subject="Photos", **people)
    fields = form(mid=mid, cn=cn, subject="Photos (edited)", **people)
    prepared_by: list[int] = []
    first_is_under_way = threading.Event()
    real = outgoing.prepare_send

    def slow_first(*args: Any, **kwargs: Any) -> Any:
        prepared = real(*args, **kwargs)
        prepared_by.append(1)
        first_is_under_way.set()
        time.sleep(0.4)  # (the first press is still preparing when the second arrives)
        return prepared

    monkeypatch.setattr(outgoing, "prepare_send", slow_first)
    sends = sends_seen(monkeypatch)

    first = asyncio.create_task(post(harness, "/mail/compose/send", fields))
    await until(first_is_under_way.is_set, "the first press to be preparing")
    second = await post(harness, "/mail/compose/send", fields)
    first = await first

    assert [first.status, second.status] == [200, 200]
    assert [await first.json(), await second.json()] == [{"ok": True, "sent": True}] * 2
    assert sorted(sends) == ["already", "sent"]
    assert len(prepared_by) == 1, "the second press prepared the message again"
    assert len(sent_copies(harness)) == 1 and len(queued(harness)) == 1
    assert received(harness, BOB) == [("Photos (edited)", ["one.bin", "two.bin"])]
    assert mids_in(mail, SpecialFolder.DRAFTS) == []


async def test_the_commit_looks_for_the_sent_copy_before_anything_else(
    mail_web,  # noqa: ANN001
) -> None:
    """Whatever happens to reach the commit twice with the same prepared message (the routes see
    to it that two presses do not, but the commit is what makes a Send safe): the second finds the
    Sent copy first - not the draft that the first one consumed, which would be "gone" - and
    stores nothing."""
    harness, mail = mail_web
    harness.add_user(BOB)
    mid, _cn = await draft_with_files(
        harness, to=[BOB, FAR], subject="Photos", files=(("p.bin", 20_000),)
    )
    data = DraftData(
        compose_id=CID,
        sender="",
        to=(Person("", BOB), Person("", FAR)),
        cc=(),
        bcc=(),
        subject="Photos",
        body=drafts.clean_body("<div>hi</div>"),
    )
    with harness.read_factory() as session:
        facts = drafts.read_send(session, mail.mailbox_id, mail.user_id, data, mid)
    prepared = drafts.prepare_web_send(facts, Config().header_limits)

    def commit() -> str:
        with session_scope(harness.factory) as session:
            return drafts.commit_web_send(
                session, mail.mailbox_id, mail.user_id, data, prepared
            ).status

    assert [commit(), commit()] == ["sent", "already"]
    assert len(sent_copies(harness)) == 1 and len(queued(harness)) == 1
    assert received(harness, BOB) == [("Photos", ["p.bin"])]


async def test_the_callers_addresses_are_looked_at_again_by_the_commit(
    mail_web,  # noqa: ANN001
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The message was prepared while the user had an alias and a draft From it. The alias is taken
    away before the commit: the commit sees the caller's identity is not the one it was prepared
    under and prepares the message again, so the gate rewrites the From to the primary address, as
    a Send made after the change would."""
    harness, mail = mail_web
    caplog.set_level(logging.INFO, logger=DRAFTS_LOGGER)
    with session_scope(harness.factory) as session:
        owner = user_by_address(session, mail.address)
        assert owner is not None
        add_alias(session, owner, ALIAS)
    mid, _cn = await draft_with_files(
        harness, to=[FAR], subject="As the alias", files=(), **{"from": ALIAS}
    )
    data = DraftData(
        compose_id=CID,
        sender=ALIAS,
        to=(Person("", FAR),),
        cc=(),
        bcc=(),
        subject="As the alias",
        body=drafts.clean_body("<div>hi</div>"),
    )
    with harness.read_factory() as session:
        facts = drafts.read_send(session, mail.mailbox_id, mail.user_id, data, mid)
    prepared = drafts.prepare_web_send(facts, Config().header_limits)
    assert prepared.submission is not None
    assert b"From: sales@example.invalid" in prepared.submission.wire_mime

    with session_scope(harness.factory) as session:
        assert remove_alias(session, ALIAS) is not None
    with session_scope(harness.factory) as session:
        outcome = drafts.commit_web_send(session, mail.mailbox_id, mail.user_id, data, prepared)

    assert outcome.status == "sent"
    (outbound,) = queued(harness)
    assert outbound[0] == mail.address and b"From: sales@example.invalid" not in outbound[2]
    said = [r.getMessage() for r in caplog.records if "prepared again" in r.getMessage()]
    assert len(said) == 1 and "the caller's addresses changed" in said[0], said


async def test_a_draft_edited_in_another_tab_between_the_save_and_the_commit_is_sent_as_it_is(
    mail_web,  # noqa: ANN001
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Another tab saves the draft (a new subject and body, and Bob taken off) after the Send has
    prepared the message. The commit sees the draft's change number has moved, and sends what the
    draft holds at that moment: it prepares the message again, inside its transaction (the way every
    Send was prepared before this item), and says so in the log."""
    harness, mail = mail_web
    harness.add_user(BOB)
    caplog.set_level(logging.INFO, logger=DRAFTS_LOGGER)
    mid, cn = await draft_with_files(harness, to=[BOB, FAR], subject="Photos")
    calls = after_first_prepare(monkeypatch, lambda: edit_elsewhere(mail, mid))

    sent = await post(
        harness, "/mail/compose/send", form(mid=mid, cn=cn, to=[BOB, FAR], subject="Photos (mine)")
    )

    assert sent.status == 200 and (await sent.json()) == {"ok": True, "sent": True}
    assert len(calls) == 2, "prepared once before the commit and once inside it"
    (copy,) = sent_copies(harness)
    assert copy["subject"] == "Edited elsewhere" and copy["files"] == ["one.bin", "two.bin"]
    assert b"Edited in another tab" in queued(harness)[0][2]
    assert queued(harness)[0][1] == [FAR]
    assert received(harness, BOB) == [], "Bob was taken off the draft before it was sent"
    assert mids_in(mail, SpecialFolder.DRAFTS) == []
    said = [r.getMessage() for r in caplog.records if "prepared again" in r.getMessage()]
    assert len(said) == 1 and "the draft changed" in said[0], said


async def test_a_draft_deleted_between_the_save_and_the_commit_answers_gone(
    mail_web,  # noqa: ANN001
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The draft is deleted in another tab after the Send has prepared the message: the commit
    answers as it answers a Send of a draft that was deleted before (410, "gone"), sends nothing
    and does not make the draft again."""
    harness, mail = mail_web
    harness.add_user(BOB)
    mid, cn = await draft_with_files(harness, to=[BOB, FAR], subject="Photos")

    def delete_elsewhere() -> None:
        with session_scope(harness.factory) as session:
            assert drafts.discard_draft(session, mail.mailbox_id, mid)

    after_first_prepare(monkeypatch, delete_elsewhere)

    gone = await post(
        harness, "/mail/compose/send", form(mid=mid, cn=cn, to=[BOB, FAR], subject="Photos")
    )

    assert gone.status == 410 and (await gone.json()) == {"gone": True}
    assert sent_copies(harness) == [] and queued(harness) == []
    assert received(harness, BOB) == [] and mids_in(mail, SpecialFolder.DRAFTS) == []


async def test_a_late_edit_the_posted_change_number_does_not_catch_is_composed_again(
    mail_web,  # noqa: ANN001
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A save that does not check the change number (``force``) is composed from the draft it read.
    Another tab attaches a file after that; the write finds the draft has moved and composes the
    MIME again from the rows it has now, inside its transaction, as every save did: the file is in
    the draft's MIME, which is what the rows say."""
    harness, mail = mail_web
    caplog.set_level(logging.INFO, logger=DRAFTS_LOGGER)
    mid, cn = await draft_with_files(harness, to=[FAR], subject="Files", files=FILES[:1])
    held: dict[str, bytes] = {}
    real = drafts.refresh_mime

    def refresh_then_attach(mailbox: Any, item: Any) -> bool:
        done = real(mailbox, item)
        if not held:
            with session_scope(harness.factory) as session:
                drafts.add_file(
                    session,
                    mail.mailbox_id,
                    mid,
                    name="late.txt",
                    content_type="text/plain",
                    content=b"added while the save was being composed",
                    change_number=None,
                    cap=drafts.MAX_ATTACHMENTS_BYTES,
                )
            held["mime"] = stored(mail, mid)["mime"]  # (what the draft held after the late file)
        return done

    monkeypatch.setattr(drafts, "refresh_mime", refresh_then_attach)

    saved = await post(
        harness,
        "/mail/compose/save",
        form(mid=mid, cn=cn, force="1", to=[FAR], subject="Files (edited)"),
    )

    assert saved.status == 200
    answer = await saved.json()
    assert sorted(a["name"] for a in answer["attachments"]) == ["late.txt", "one.bin"]
    after = stored(mail, mid)
    assert after["subject"] == "Files (edited)" and after["files"] == ["late.txt", "one.bin"]
    assert b"late.txt" in after["mime"]
    assert unboundaried(after["mime"]) == composed_from_rows(mail, mid, previous=held["mime"])
    said = [r.getMessage() for r in caplog.records if "composed again" in r.getMessage()]
    assert len(said) == 1 and "changed since" in said[0], said


async def test_a_save_whose_sender_alias_was_removed_meanwhile_is_composed_again(
    mail_web,  # noqa: ANN001
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The MIME was composed From the alias the page chose; the alias is taken away before the
    write. The write chooses the sender again (the primary address, as it always did for an address
    the user no longer has), sees the plan was made for another, and composes the MIME again."""
    harness, mail = mail_web
    caplog.set_level(logging.INFO, logger=DRAFTS_LOGGER)
    with session_scope(harness.factory) as session:
        owner = user_by_address(session, mail.address)
        assert owner is not None
        add_alias(session, owner, ALIAS)
    fields = {"to": [FAR], "from": ALIAS}
    saved = await (
        await post(harness, "/mail/compose/save", form(subject="First", **fields))
    ).json()
    removed = []
    real = drafts.refresh_mime

    def refresh_then_remove_the_alias(mailbox: Any, item: Any) -> bool:
        done = real(mailbox, item)
        if not removed:
            removed.append(1)
            with session_scope(harness.factory) as session:
                assert remove_alias(session, ALIAS) is not None
        return done

    monkeypatch.setattr(drafts, "refresh_mime", refresh_then_remove_the_alias)

    edited = await post(
        harness,
        "/mail/compose/save",
        form(mid=saved["mid"], cn=saved["cn"], subject="Second", **fields),
    )

    assert edited.status == 200
    after = stored(mail, saved["mid"])
    assert after["subject"] == "Second"
    assert b"From: alice@example.invalid" in after["mime"]
    assert b"sales@example.invalid" not in after["mime"].split(b"\r\n\r\n", 1)[0]
    said = [r.getMessage() for r in caplog.records if "composed again" in r.getMessage()]
    assert len(said) == 1 and "the sender's addresses changed" in said[0], said


async def test_a_planned_forward_that_is_not_the_draft_delivery_made_is_composed_again(
    mail_web,  # noqa: ANN001
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The MIME of a forward's first save is composed before the draft exists, from what delivery
    is expected to make of its first MIME. If the draft delivery makes is not that (here: the
    expectation is wrong about a recipient), the write does not store the planned MIME: it composes
    the MIME from the rows it has, inside its transaction, and says so."""
    harness, mail = mail_web
    caplog.set_level(logging.INFO, logger=DRAFTS_LOGGER)
    original = mail.deliver(
        subject="Photos",
        text="see",
        attachments=[("a.bin", "application/octet-stream", b"A" * 5000)],
    )
    real = drafts._delivered_rows  # noqa: SLF001

    def wrong_about_the_recipients(parsed: Any) -> Any:
        return [row for row in real(parsed) if row.recipient_type != 1]

    monkeypatch.setattr(drafts, "_delivered_rows", wrong_about_the_recipients)

    saved = await post(
        harness,
        "/mail/compose/save",
        form(to=[FAR], subject="Fwd: Photos", forward=original, forward_keep="0"),
    )

    assert saved.status == 200
    answer = await saved.json()
    first = first_mime(mail, to=[FAR], subject="Fwd: Photos", body="<div>hi</div>")
    assert unboundaried(stored(mail, answer["mid"])["mime"]) == composed_from_rows(
        mail, answer["mid"], previous=first
    )
    assert b"a.bin" in stored(mail, answer["mid"])["mime"]
    said = [r.getMessage() for r in caplog.records if "composed again" in r.getMessage()]
    assert len(said) == 1 and "not the one that was planned" in said[0], said


async def test_a_save_that_changes_nothing_or_conflicts_does_not_take_the_write_lock(
    mail_web,  # noqa: ANN001
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Answers the read step can give by itself - nothing to write, a stale change number, a draft
    that is gone - are given without a write transaction of the draft's."""
    harness, mail = mail_web
    seen: list[str] = []
    real = DbWork.write

    async def spy(self: DbWork, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        seen.append(getattr(fn, "__name__", "?"))
        return await real(self, fn, *args, **kwargs)

    monkeypatch.setattr(DbWork, "write", spy)
    fields = {"to": [FAR], "subject": "Same"}
    saved = await (await post(harness, "/mail/compose/save", form(**fields))).json()
    seen.clear()

    same = await post(
        harness, "/mail/compose/save", form(mid=saved["mid"], cn=saved["cn"], **fields)
    )
    assert same.status == 200 and (await same.json())["cn"] == saved["cn"]
    stale = await post(
        harness, "/mail/compose/save", form(mid=saved["mid"], cn=saved["cn"] - 1, **fields)
    )
    assert stale.status == 409 and (await stale.json())["cn"] == saved["cn"]
    nowhere = await post(harness, "/mail/compose/save", form(mid=999_999, cn=1, **fields))
    assert nowhere.status == 410

    assert not any(name in ("save_draft", "write_save") for name in seen), seen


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
    monkeypatch.setattr(submission, "LARGE_SEND_WAIT", 4.0)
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


async def test_the_slot_is_held_from_before_the_compute_to_after_the_commit(
    mail_web,  # noqa: ANN001
    monkeypatch: pytest.MonkeyPatch,
    small_slots: SlotLog,
) -> None:
    """A large web Send takes its slot before the preparation (on one executor thread) and keeps it
    through the commit (on another): while the commit runs, a second large message finds no free
    slot, and once the request is over the slot is free again."""
    harness, mail = mail_web
    mid, cn = await draft_with_files(
        harness, to=[FAR], subject="Photos", files=(("p.bin", 40_000),)
    )
    real = drafts.commit_web_send
    during: list[str] = []

    def commit_while_asking(*args: Any, **kwargs: Any) -> Any:
        during.append("free" if small_slots.got_a_slot() else "taken")
        return real(*args, **kwargs)

    monkeypatch.setattr(drafts, "commit_web_send", commit_while_asking)
    sent = await post(
        harness, "/mail/compose/send", form(mid=mid, cn=cn, to=[FAR], subject="Photos")
    )

    assert sent.status == 200 and during == ["taken"], during
    assert small_slots.got_a_slot(), "the slot was given back when the request was over"


async def test_the_slot_is_given_back_when_the_commit_fails(
    mail_web,  # noqa: ANN001
    monkeypatch: pytest.MonkeyPatch,
    small_slots: SlotLog,
) -> None:
    harness, mail = mail_web
    mid, cn = await draft_with_files(
        harness, to=[FAR], subject="Photos", files=(("p.bin", 40_000),)
    )

    def fail(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("the commit failed (a test)")

    monkeypatch.setattr(drafts, "commit_web_send", fail)
    failed = await post(
        harness, "/mail/compose/send", form(mid=mid, cn=cn, to=[FAR], subject="Photos")
    )

    assert failed.status == 500
    assert small_slots.got_a_slot(), "a leaked slot would keep every later large send waiting"
    assert sent_copies(harness) == [] and len(mids_in(mail, SpecialFolder.DRAFTS)) == 1


async def test_a_rule_forward_the_commit_records_is_composed_by_the_web_under_the_sends_slot(
    mail_web,  # noqa: ANN001
    small_slots: SlotLog,
) -> None:
    """Bob has a rule that forwards what he gets. The delivery to Bob, made by the Send's commit,
    only RECORDS the forward (a ``composing`` outbound row): it used to compose and submit it
    inside the commit, as a send of its own that counted as inside the Send's slot
    (``admitting``) so that it did not wait for the one slot there is, which the Send holds. Now the
    commit composes nothing and waits for nothing, and the web's own step after the commit
    (``DbWork.settle``) composes it, on a thread that counts as inside the same slot:
    no relay pass is needed (there is none here), the forward is queued when the request returns,
    and it did not wait for the slot its own Send holds."""
    harness, mail = mail_web
    bob = harness.add_user(BOB)
    with session_scope(harness.factory) as session:
        session.add(
            InboxRule(
                mailbox_id=bob.mailbox_id,
                rule_id="f" * 32,
                display_name="forward everything",
                conditions_json=json.dumps(
                    {"predicate": "", "conditions_xml": "", "exceptions_xml": ""}
                ),
                actions_json=json.dumps([{"forward": ["elsewhere@example.invalid"]}]),
            )
        )
    mid, cn = await draft_with_files(
        harness, to=[BOB], subject="Photos", files=(("p.bin", 40_000),)
    )

    sent = await post(
        harness, "/mail/compose/send", form(mid=mid, cn=cn, to=[BOB], subject="Photos")
    )

    assert sent.status == 200
    assert not any("waits for a large-send slot" in line for line in small_slots.lines), (
        "the forward waited for the slot its own send holds"
    )
    with session_scope(harness.factory) as session:
        rows = [
            (str(r.state), json.loads(r.envelope_to))
            for r in session.scalars(select(OutboundMessage).order_by(OutboundMessage.id))
        ]
    assert rows == [("queued", ["elsewhere@example.invalid"]), ("sent", [])], (
        "the forward is queued as the request returns: composed by the web's own step"
    )
    assert small_slots.got_a_slot(), "the Send gave its slot back"


def test_a_slot_handle_is_taken_on_one_thread_and_given_back_on_another(
    small_slots: SlotLog,
) -> None:
    """The handle is held by the object, not by a thread: taken where the message is prepared and
    released where the request ends. Releasing twice gives back only once."""
    slot = submission.LargeMessageSlot()
    taken: list[bool] = []
    thread = threading.Thread(target=lambda: taken.append(slot.take(31_000)))
    thread.start()
    thread.join(5)
    assert taken == [True]
    assert not small_slots.got_a_slot(), "the handle holds the one slot"

    slot.release()
    assert small_slots.got_a_slot()
    other = submission.LargeMessageSlot()
    assert other.take(31_000)
    slot.release()  # (again: it must not give back the slot another handle holds)
    assert not small_slots.got_a_slot()
    other.release()
    assert small_slots.got_a_slot()


def test_a_slot_handle_released_before_or_while_it_takes_holds_nothing(
    small_slots: SlotLog,
) -> None:
    """A request that ends while its preparation still waits for a slot must not leave one held
    for ever: the slot is given straight back when the wait is over."""
    never = submission.LargeMessageSlot()
    never.release()
    assert never.take(31_000) is False and small_slots.got_a_slot()

    holder = submission.LargeMessageSlot()
    assert holder.take(31_000)
    waiting = submission.LargeMessageSlot()
    outcome: list[bool] = []
    thread = threading.Thread(target=lambda: outcome.append(waiting.take(31_000, wait=True)))
    thread.start()
    deadline = time.monotonic() + 5
    while not any("waits for a large-send slot" in line for line in small_slots.lines):
        assert time.monotonic() < deadline, "the second handle did not wait"
        time.sleep(0.01)
    waiting.release()
    holder.release()
    thread.join(5)
    assert outcome == [False], "released while it waited: it did not keep the slot it was given"
    assert small_slots.got_a_slot()


def test_the_thread_that_commits_counts_as_inside_a_held_slot(small_slots: SlotLog) -> None:
    """``admitting`` marks the calling thread as inside the slot while the block runs (a send made
    there passes, as one made inside ``large_message_slot`` does) and no longer afterwards."""
    slot = submission.LargeMessageSlot()
    assert slot.take(31_000)
    timings: list[float] = []

    def commit() -> None:
        with slot.admitting():
            started = time.monotonic()
            with submission.large_message_slot(31_000, wait=True):  # (the slot is held: no wait)
                pass
            timings.append(time.monotonic() - started)
        with submission.large_message_slot(31_999, wait=False):  # (not inside any more)
            pass

    thread = threading.Thread(target=commit)
    thread.start()
    thread.join(10)
    assert timings and timings[0] < 2.0, "a send inside the commit waited for the slot"
    assert not any("waits for a large-send slot" in line for line in small_slots.lines)
    assert any("a send of 31999 bytes found no free" in line for line in small_slots.lines)
    slot.release()


def test_a_message_under_the_large_size_holds_no_slot_and_admits_nobody(
    small_slots: SlotLog,
) -> None:
    small = submission.LargeMessageSlot()
    assert small.take(100) is False
    holder = submission.LargeMessageSlot()
    assert holder.take(31_000)

    def commit() -> None:
        # a small message: nothing to be inside of
        with small.admitting(), submission.large_message_slot(31_998, wait=False):
            pass

    thread = threading.Thread(target=commit)
    thread.start()
    thread.join(10)
    assert any("a send of 31998 bytes found no free" in line for line in small_slots.lines)
    holder.release()
    small.release()
    assert small_slots.got_a_slot()


def test_a_slot_handle_takes_once(small_slots: SlotLog) -> None:
    slot = submission.LargeMessageSlot()
    assert slot.take(31_000)
    with pytest.raises(RuntimeError, match="takes a slot once"):
        slot.take(31_000)
    slot.release()
    assert small_slots.got_a_slot()


# --------------------------------------------------------------------------- #
# The in-flight limit, the plain data, the steps on their own
# --------------------------------------------------------------------------- #


async def test_each_call_of_a_send_takes_its_turn_of_the_per_key_limit(
    mail_web,  # noqa: ANN001
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Send makes several calls (read, compute, write ...) one after the other: one is in flight
    for the browser at a time, and Sends from one session never have more than the limit."""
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
    mid, cn = await draft_with_files(harness, to=[FAR], subject="One", files=())
    peak.clear()

    sent = await post(
        harness, "/mail/compose/send", form(mid=mid, cn=cn, to=[FAR], subject="One (sent)")
    )
    assert sent.status == 200 and max(peak.values()) == 1, peak

    answers = await asyncio.gather(
        *(
            post(
                harness,
                "/mail/compose/send",
                form(compose_id=f"{n:032x}", to=[FAR], subject=f"More {n}"),
            )
            for n in (1, 2, 3)
        )
    )
    assert [a.status for a in answers] == [200, 200, 200]
    assert max(peak.values()) <= 2, peak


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
    ORM object, and a snapshot kept in a session would hold a read open), and the compute steps run
    with no session at all."""
    harness, mail = mail_web
    mid, cn = await draft_with_files(harness, to=[BOB, FAR], subject="Files")
    data = DraftData(
        compose_id=CID,
        sender="",
        to=(Person("", FAR),),
        cc=(),
        bcc=(),
        subject="Files (edited)",
        body=drafts.clean_body("<p>Edited</p>"),
    )
    with harness.read_factory() as session:
        facts = drafts.read_save(
            session, mail.mailbox_id, mail.user_id, data, mid=mid, change_number=cn
        )
    assert facts.outcome is None and facts.snapshot is not None
    assert facts.snapshot.change_number == cn
    assert _orm_objects_in(facts) == []
    with no_database():
        plan = drafts.plan_save(facts, data)
    assert plan is not None and _orm_objects_in(plan) == []

    with harness.read_factory() as session:
        send_facts = drafts.read_send(session, mail.mailbox_id, mail.user_id, data, mid)
    assert send_facts.outcome is None and send_facts.snapshot is not None
    assert _orm_objects_in(send_facts) == []
    with no_database():
        prepared = drafts.prepare_web_send(send_facts, Config().header_limits)
    assert prepared.refusal is None and _orm_objects_in(prepared) == []
    assert prepared.change_number == send_facts.snapshot.change_number


async def test_read_send_says_already_or_gone_for_a_draft_that_is_not_there(
    mail_web,  # noqa: ANN001
) -> None:
    """A draft that is gone when the Send reads it is "already" if its Sent copy is there (a Send
    of the same compose finished meanwhile), and "gone" if not (it was deleted)."""
    harness, mail = mail_web
    mid, cn = await draft_with_files(harness, to=[FAR], subject="Once", files=())
    sent = await post(harness, "/mail/compose/send", form(mid=mid, cn=cn, to=[FAR], subject="Once"))
    assert sent.status == 200
    data = DraftData(
        compose_id=CID,
        sender="",
        to=(Person("", FAR),),
        cc=(),
        bcc=(),
        subject="Once",
        body=drafts.clean_body("<div>hi</div>"),
    )
    with harness.read_factory() as session:
        after = drafts.read_send(session, mail.mailbox_id, mail.user_id, data, mid)
        never = drafts.read_send(
            session,
            mail.mailbox_id,
            mail.user_id,
            dataclasses.replace(data, compose_id=OTHER_CID),
            mid,
        )
    assert after.outcome == drafts.SendOutcome("already") and after.snapshot is None
    assert never.outcome == drafts.SendOutcome("gone") and never.snapshot is None


#: Shapes of a new draft, as the page posts them, for the test that holds the rows planned for a
#: draft that does not exist yet to the rows delivery stores for it.
DELIVERED_SHAPES = {
    "one recipient": {"to": [FAR]},
    "names with specials": {
        "to": [
            '"Ada, Jr." <ada@example.invalid>',
            "Jos\u00e9 M\u00fcller <jose@example.invalid>",
            '"Say \\"hi\\"" <q@example.invalid>',
        ],
        "cc": ["Cy <cy@example.invalid>"],
    },
    "a long name": {"to": [f'"{"N" * 150} Long" <long@example.invalid>']},
    "only carbon copies": {"cc": ["cc@example.invalid"], "bcc": [BLIND]},
    "threading": {
        "to": [FAR],
        "references": "<a@t.invalid> <b@t.invalid>",
        "in_reply_to": "<b@t.invalid>",
    },
}


@pytest.mark.parametrize("shape", list(DELIVERED_SHAPES))
async def test_the_rows_planned_for_a_new_draft_are_the_rows_delivery_stores(
    mail_web,  # noqa: ANN001
    shape: str,
) -> None:
    """A forward's MIME is composed before its draft exists, from the rows delivery is expected to
    store for the draft's first MIME (``drafts._delivered_rows``): this holds that to what
    ``deliver`` stores, for a sender with a name that needs quoting and for recipients whose names
    do. If delivery ever stores a draft differently, this fails here (and the write, which checks
    the same thing, composes the MIME in the transaction until it is put right)."""
    harness, mail = mail_web
    with session_scope(harness.factory) as session:
        owner = user_by_address(session, mail.address)
        assert owner is not None
        owner.display_name = "Alice \u00dcnicode, PhD"
    data = _data_of(
        {
            "subject": "Caf\u00e9 \u2014 \u2603",
            "body": "<p>caf\u00e9</p>",
            **DELIVERED_SHAPES[shape],
        }
    )
    with session_scope(harness.factory) as session:
        identity = drafts._identity_for(drafts.identities(session, mail.user_id), "")  # noqa: SLF001
        message_id = drafts.web_message_id(CID, drafts.primary_domain(session, mail.mailbox_id))
        raw = drafts._raw_draft(identity, data, message_id)  # noqa: SLF001
        mailbox = session.get(Mailbox, mail.mailbox_id)
        assert mailbox is not None
        item = deliver(session, mailbox, raw, folder_role=SpecialFolder.DRAFTS)
        stored_rows = [
            (int(r.recipient_type), r.email_address, r.display_name) for r in item.recipients
        ]
        stored_columns = (item.subject, item.body, item.native_body_type)

    parsed = parse_message(raw)
    planned = [
        (r.recipient_type, r.email_address, r.display_name)
        for r in drafts._delivered_rows(parsed)  # noqa: SLF001
    ]
    assert planned == stored_rows
    assert (parsed.subject, parsed.native_body, parsed.native_body_type) == stored_columns


async def test_save_draft_and_send_draft_still_answer_in_line_on_a_given_session(
    mail_web,  # noqa: ANN001
) -> None:
    """Direct callers (the parity tests, scripts) pass a session and get an answer: the three
    phases run in line on it, with the answers the page has always had."""
    harness, mail = mail_web
    harness.add_user(BOB)
    data = DraftData(
        compose_id=CID,
        sender="",
        to=(Person("", BOB), Person("", FAR)),
        cc=(),
        bcc=(Person("", BLIND),),
        subject="In line",
        body=drafts.clean_body("<p>In line</p>"),
    )
    nobody = dataclasses.replace(data, compose_id=OTHER_CID, to=(), bcc=())

    def call(function: Callable[..., Any], payload: DraftData, **keywords: Any) -> Any:
        keywords.setdefault("mid", None)
        keywords.setdefault("change_number", None)
        with session_scope(harness.factory) as session:
            return function(session, mail.mailbox_id, mail.user_id, payload, **keywords)

    assert call(drafts.send_draft, nobody) == drafts.SendOutcome(
        "invalid", "Add at least one recipient."
    )
    saved = call(drafts.save_draft, data)
    assert saved.status == "ok"
    assert call(drafts.save_draft, data, mid=saved.mid, change_number=saved.change_number) == saved
    stale = call(drafts.save_draft, data, mid=saved.mid, change_number=saved.change_number - 1)
    assert (stale.status, stale.change_number) == ("conflict", saved.change_number)
    assert call(
        drafts.send_draft, data, mid=saved.mid, change_number=saved.change_number
    ) == drafts.SendOutcome("sent")
    assert call(
        drafts.send_draft, data, mid=saved.mid, change_number=saved.change_number
    ) == drafts.SendOutcome("already")
    assert call(drafts.save_draft, data, mid=saved.mid, change_number=None).status == "sent"
    other = dataclasses.replace(data, compose_id=OTHER_CID)
    assert call(drafts.send_draft, other, mid=saved.mid).status == "gone"
    assert [c["subject"] for c in sent_copies(harness)] == ["In line"]
    assert received(harness, BOB) == [("In line", [])]
    assert [q[1] for q in queued(harness)] == [[BLIND, FAR]]


# --------------------------------------------------------------------------- #
# The same rows: the routes against the functions as they were before this item
# --------------------------------------------------------------------------- #


def _old_update(
    session: Session, mailbox_id: int, item: Item, data: DraftData, identity: drafts.Identity
) -> bool:
    """``drafts._update`` as it was before the split: the rows, then the MIME composed in line."""
    from pyexchangeserver.compose import body_preview, refresh_mime

    rows = drafts._rows(data, identity)  # noqa: SLF001
    same = (
        (item.subject or "") == data.subject
        and (item.body or "").rstrip() == data.body.rstrip()
        and item.native_body_type == 2
        and drafts._signature_of(item.recipients) == drafts._signature_of(rows)  # noqa: SLF001
        and (drafts._stored(item, drafts.MSG_REFERENCES) or "") == data.references.strip()  # noqa: SLF001
        and (drafts._stored(item, drafts.MSG_IN_REPLY_TO) or "") == data.in_reply_to.strip()  # noqa: SLF001
        and (drafts._stored(item, drafts.SOURCE_KEY) or "") == data.source  # noqa: SLF001
    )
    if same:
        return False
    keep = [r for r in item.recipients if r.recipient_type not in drafts._EDITED_KINDS]  # noqa: SLF001
    for row in list(item.recipients):
        if row not in keep:
            item.recipients.remove(row)
    item.recipients.extend(rows)
    item.subject = data.subject
    item.body = data.body
    item.native_body_type = 2
    item.body_preview = body_preview(data.body, 2)
    drafts._threading(item, data)  # noqa: SLF001
    refresh_mime(drafts._mailbox(session, mailbox_id), item)  # noqa: SLF001
    touch_item(session, item)
    return True


def _old_save_draft(
    session: Session,
    mailbox_id: int,
    user_id: int,
    data: DraftData,
    *,
    mid: int | None,
    change_number: int | None,
    force: bool = False,
    config: Config | None = None,
    sending: bool = False,
) -> drafts.DraftOutcome:
    """``drafts.save_draft`` as it was before the split."""
    item, early = drafts._resolve(session, mailbox_id, data.compose_id, mid)  # noqa: SLF001
    if early is not None:
        return early
    identity = drafts._identity_for(drafts.identities(session, user_id), data.sender)  # noqa: SLF001
    cap = drafts.attachments_cap(config)
    if item is None:
        files: list[Any] = []
        left_out = 0
        if data.forward_from is not None and data.forward_keep:
            files, left_out = drafts._forwardable(  # noqa: SLF001
                session, mailbox_id, data.forward_from, data.forward_keep, cap
            )
        if left_out and sending:
            return drafts.DraftOutcome("invalid", error=drafts._over_cap(left_out, cap))  # noqa: SLF001
        item = drafts._create(session, mailbox_id, user_id, data, identity, config, files)  # noqa: SLF001
        return drafts.DraftOutcome(
            "ok",
            item.mid,
            item.change_number,
            attachments=drafts._attachment_infos(item),  # noqa: SLF001
            note=drafts._over_cap(left_out, cap) if left_out else "",  # noqa: SLF001
        )
    if not force and change_number is not None and item.change_number != change_number:
        return drafts.DraftOutcome("conflict", item.mid, item.change_number)
    _old_update(session, mailbox_id, item, data, identity)
    return drafts.DraftOutcome(
        "ok",
        item.mid,
        item.change_number,
        attachments=drafts._attachment_infos(item),  # noqa: SLF001
    )


def _old_send_draft(
    session: Session,
    mailbox_id: int,
    user_id: int,
    data: DraftData,
    *,
    mid: int | None,
    change_number: int | None,
    force: bool = False,
    config: Config | None = None,
) -> drafts.SendOutcome:
    """``drafts.send_draft`` as it was before the split: everything inside the one transaction."""
    mailbox = drafts._mailbox(session, mailbox_id)  # noqa: SLF001
    domain = drafts.primary_domain(session, mailbox_id)
    message_id = drafts.web_message_id(data.compose_id, domain)
    if drafts._by_message_id(session, mailbox_id, message_id, SpecialFolder.SENT) is not None:  # noqa: SLF001
        return drafts.SendOutcome("already")
    if not data.recipients:
        return drafts.SendOutcome("invalid", "Add at least one recipient.")
    saved = _old_save_draft(
        session,
        mailbox_id,
        user_id,
        data,
        mid=mid,
        change_number=change_number,
        force=force,
        config=config,
        sending=True,
    )
    if saved.status == "sent":
        return drafts.SendOutcome("already")
    if saved.status != "ok" or saved.mid is None:
        return drafts.SendOutcome(saved.status, saved.error, saved.change_number)
    item = drafts.find_draft(session, mailbox_id, saved.mid)
    assert item is not None
    user = session.get(User, user_id)
    assert user is not None
    try:
        prepared = outgoing.prepare_send(
            mailbox,
            item,
            header_limits=config.header_limits if config is not None else DEFAULT_LIMITS,
            identity_gate=lambda raw: enforce_send_identity(session, user, raw),
            relay_meetings=False,
            header_only=True,
            finalize=lambda raw: drafts.finalize_for_send(raw, message_id),
        )
    except outgoing.SendRefused as refused:
        return drafts.SendOutcome("invalid", drafts._REFUSALS[refused.reason])  # noqa: SLF001
    drafts._release_bodies(session, item)  # noqa: SLF001
    outgoing.complete_send(
        session,
        mailbox,
        item,
        prepared,
        save_copy=True,
        copy_mailbox=mailbox,
        saved_folder=None,
        config=config,
    )
    source = drafts._stored(item, drafts.SOURCE_KEY) or ""  # noqa: SLF001
    verb_text, _, source_mid = source.partition(":")
    verb, replied_mid = parse_uint(verb_text), parse_uint(source_mid)
    if verb in drafts._VERBS.values() and replied_mid is not None:  # noqa: SLF001
        original = drafts._original(session, mailbox_id, replied_mid)  # noqa: SLF001
        if original is not None:
            record_verb(session, original, verb)
    delete_item(session, item)
    return drafts.SendOutcome("sent")


def _everything(factory: sessionmaker[Session]) -> dict[str, list[Any]]:
    """Every row a save and a send leave, as plain values, with the clock left out (the Date the
    wire copy is stamped with, the time of a reply mark, the conversation index)."""

    def mime(raw: bytes | None) -> str:
        text = (raw or b"").decode("utf-8", "replace")
        text = re.sub(r"(?m)^Date: .*$", "Date: <now>", text)
        return re.sub(r"={5,}\d+==", "=====<boundary>==", text)  # (the email package's random one)

    out: dict[str, list[Any]] = {"items": [], "outbound": [], "tombstones": []}
    with session_scope(factory) as session:
        roles = {f.id: f.special_role for f in session.scalars(select(Folder))}
        for item in session.scalars(select(Item).order_by(Item.id)):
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
                    item.conversation_id,
                    mime(item.mime_blob),
                    [
                        (int(r.recipient_type), r.email_address, r.display_name)
                        for r in item.recipients
                    ],
                    [
                        (
                            a.attach_number,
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
                    sorted(
                        (
                            p.prop_key,
                            p.prop_type,
                            None if p.prop_key == LAST_VERB_TIME_KEY else p.value_text,
                        )
                        for p in item.properties
                    ),
                )
            )
        for row in session.scalars(select(OutboundMessage).order_by(OutboundMessage.id)):
            out["outbound"].append(
                (
                    row.mailbox_id,
                    row.envelope_from,
                    row.envelope_to,
                    str(row.state),
                    row.client_id,
                    mime(row.mime_blob),
                )
            )
        for tomb in session.scalars(select(ItemTombstone).order_by(ItemTombstone.id)):
            out["tombstones"].append(
                (tomb.mailbox_id, tomb.folder_fid, tomb.mid, tomb.change_number)
            )
    return out


#: The requests of the page, each ``(kind, fields)``: "save" and "send" post a form, "attach"
#: uploads a file to the draft the earlier requests made (``{orig}`` is the mid of the message the
#: forward and the reply answer). They run through the routes on one database and through the old
#: functions on another; the rows must come out equal.
SEQUENCES: dict[str, list[tuple[str, Any]]] = {
    "a plain send to a remote recipient": [
        ("send", {"to": [FAR], "subject": "Plain", "body": "<p>Plain</p>"}),
    ],
    "files, a blind and a local recipient, an edit not yet autosaved": [
        ("save", {"to": [BOB, FAR], "bcc": [BLIND], "subject": "Photos"}),
        ("attach", ("one.bin", 40_000)),
        ("attach", ("two.bin", 30_000)),
        ("send", {"to": [BOB, FAR], "bcc": [BLIND], "subject": "Photos (edited)"}),
    ],
    "edits to the recipients, the subject, the body and the threading": [
        ("save", {"to": ['"Ada, Jr." <ada@example.invalid>'], "cc": [FAR], "subject": "A"}),
        ("attach", ("one.bin", 5_000)),
        (
            "save",
            {
                "to": ["José Müller <jose@example.invalid>"],
                "bcc": [BLIND],
                "subject": "B — café",
                "body": "<p>café and ☃</p>",
                "references": "<r1@t.invalid> <r2@t.invalid>",
                "in_reply_to": "<r2@t.invalid>",
            },
        ),
        ("save", {"to": [FAR], "subject": "C", "body": "<p>C</p>"}),
        ("send", {"to": [FAR], "subject": "C", "body": "<p>C</p>"}),
    ],
    "a From the user may not use": [
        ("send", {"from": "ceo@bank.example", "to": [FAR], "subject": "Forged"}),
    ],
    "an alias": [
        ("send", {"from": ALIAS, "to": [BOB, FAR], "subject": "As the alias"}),
    ],
    "a forward that takes the original's files": [
        (
            "save",
            {
                "to": [BOB],
                "bcc": [BLIND],
                "subject": "Fwd: Original",
                "forward": "{orig}",
                "forward_keep": "0,1",
                "source": "104:{orig}",
            },
        ),
        (
            "send",
            {
                "to": [BOB],
                "bcc": [BLIND],
                "subject": "Fwd: Original",
                "forward": "{orig}",
                "forward_keep": "0,1",
                "source": "104:{orig}",
            },
        ),
    ],
    "a reply marks the original": [
        (
            "send",
            {
                "to": [BOB],
                "subject": "Re: Original",
                "in_reply_to": "<orig@t.invalid>",
                "references": "<orig@t.invalid>",
                "source": "102:{orig}",
            },
        ),
    ],
    "a Send twice and a late autosave": [
        ("send", {"to": [BOB], "subject": "Once"}),
        ("send", {"to": [BOB], "subject": "Once"}),
        ("save", {"to": [BOB], "subject": "Once (late)"}),
    ],
}


def _data_of(fields: dict[str, Any]) -> DraftData:
    """The ``DraftData`` the routes make of the form of ``fields``."""

    def people(name: str) -> tuple[Person, ...]:
        found, bad = drafts.parse_people(fields.get(name, []), limit=drafts.MAX_RECIPIENTS)
        assert not bad
        return tuple(found)

    source = fields.get("source", "")
    return DraftData(
        compose_id=CID,
        sender=fields.get("from", ""),
        to=people("to"),
        cc=people("cc"),
        bcc=people("bcc"),
        subject=drafts.header_safe(strip_xml_illegal(fields.get("subject", "")))[
            : drafts.SUBJECT_MAX
        ],
        body=compose_routes._clean_body(fields.get("body", "<div>hi</div>")),  # noqa: SLF001
        in_reply_to=strip_xml_illegal(fields.get("in_reply_to", ""))[:998],
        references=strip_xml_illegal(fields.get("references", ""))[:4000],
        source=source if compose_routes._SOURCE.match(source) else "",  # noqa: SLF001
        forward_from=parse_id(fields.get("forward")),
        forward_keep=parse_mids(fields.get("forward_keep")),
    )


def _route_status(status: int, body: dict[str, Any]) -> str:
    """The status of the outcome a route's answer stands for."""
    if status in (409, 410, 422):
        return {409: "conflict", 410: "gone", 422: "invalid"}[status]
    return "sent" if body.get("sent") else "ok"


@pytest.mark.parametrize("name", list(SEQUENCES))
async def test_the_routes_leave_the_rows_the_old_code_left(
    mail_web,  # noqa: ANN001
    tmp_path: Path,
    name: str,
) -> None:
    """The same requests, once through the routes and once through the functions as they were: the
    same drafts, Sent copies, local copies, outbound rows and tombstones, with the same change
    numbers and the same answers. (It passes on the code before the item too.)"""
    harness, mail = mail_web
    harness.add_user(BOB)
    raw = build_message(
        subject="Original",
        text="the original",
        message_id="<orig@t.invalid>",
        attachments=[("a.txt", "text/plain", b"AAA"), ("b.txt", "text/plain", b"BBB" * 100)],
    )
    original = mail.deliver(raw)
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'reference.db'}")
    try:
        init_schema(engine)
        reference = create_session_factory(engine)
        with session_scope(reference) as session:
            alice = create_user(session, mail.address, "pw")
            create_user(session, BOB, "pw")
            assert alice.mailbox is not None
            assert deliver(session, alice.mailbox, raw).mid == original
        for factory in (harness.factory, reference):
            with session_scope(factory) as session:
                owner = user_by_address(session, mail.address)
                assert owner is not None
                add_alias(session, owner, ALIAS)

        mid: int | None = None  # the draft the requests so far have made
        cn: int | None = None
        for kind, spec in SEQUENCES[name]:
            if kind == "attach":
                file_name, size = spec
                content = _content(file_name, size)
                assert mid is not None
                with session_scope(reference) as session:
                    drafts.add_file(
                        session,
                        mail.mailbox_id,
                        mid,
                        name=file_name,
                        content_type="application/octet-stream",
                        content=content,
                        change_number=None,
                        cap=drafts.MAX_ATTACHMENTS_BYTES,
                    )
                cn = (await upload(harness, mid, cn, file_name, content))["cn"]
                continue
            fields = {
                key: [v.format(orig=original) for v in value]
                if isinstance(value, list)
                else value.format(orig=original)
                for key, value in spec.items()
            }
            held = {"mid": mid, "cn": cn} if mid else {}
            answer = await post(
                harness,
                "/mail/compose/send" if kind == "send" else "/mail/compose/save",
                form(**held, **fields),
            )
            body = await answer.json()
            function = _old_send_draft if kind == "send" else _old_save_draft
            with session_scope(reference) as session:
                old: Any = function(
                    session,
                    mail.mailbox_id,
                    mail.user_id,
                    _data_of(fields),
                    mid=mid,
                    change_number=cn,
                    config=harness.config,
                )
            wanted = "sent" if old.status == "already" else old.status
            assert _route_status(answer.status, body) == wanted, (kind, answer.status, body, old)
            if kind == "save" and old.status == "ok":
                assert (body["mid"], body["cn"]) == (old.mid, old.change_number)
                mid, cn = old.mid, old.change_number
            elif wanted == "sent":
                mid = cn = None
        assert _everything(harness.factory) == _everything(reference)
    finally:
        engine.dispose()
