"""The web's Send composes the rule sends its commit recorded.

A rule's forward, redirect and reply are composed outside the delivery's write transaction: the
delivery only RECORDS them (an outbound row in the state ``composing``) and its caller composes
them after its commit, from the bytes it holds (``pendingsend.py``). The web's Send was left to the
relay, which composes a row only once its grace has passed (10 s) and from the STORED message, so
two things a user would see followed: a forward fired by a web Send to a local mailbox left 10 to
25 s later than before, and was not sent at all when a later rule deleted the item (the row ends
``failed``: the message it is composed from is gone). Now the Send has a fourth step. After the
write that commits it has returned, the sends the commit recorded (carried out of the write in
``SendOutcome.recorded``, so nothing is composed inside it) are composed on the web's executor
(``DbWork.settle``), outside any write transaction, by the code the other callers use, with the
Send's large-message slot counted as held by the thread that composes. These tests pin:

* that the forward is queued when the request returns, with no relay pass, and that what is sent
  is, byte for byte, what the engine that composed inside the commit sent (a digest per case,
  recorded from that engine run by the same Send through the same routes; the verbatim copy of it
  was retired): plain, with a file, as an attachment, to a local and a remote mailbox, a reply; and
  that a forward is sent when a later rule deletes the item;
* the lock: nothing large runs inside a write transaction, and the composition starts after the
  Send's own commit;
* the slot: a large Send's forward takes no slot of its own, and a small Send whose forward is
  large waits for one outside any transaction;
* the failures: a composing step that raises, or a forward that cannot be composed, changes
  nothing the client gets and leaves the row to the relay (or ends it ``failed``); a Send whose
  commit fails, conflicts or finds its draft gone composes nothing;
* the steps on their own: ``DbWork.settle``, the outcome that carries the recorded sends (and does
  not say so), and the in-line ``send_draft``, which leaves them on its session.

Names the item adds are used where they are needed (never at import), so that each test fails by
itself on the code before it.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import random
import re
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.generator import Generator
from typing import Any
from uuid import uuid4

import pytest
from aiohttp import FormData
from sqlalchemy import select, update

from pyexchangeserver.ews.items import encode_item_id
from pyexchangeserver.rules import engine as engine_module
from pyexchangeserver.smtp import submission
from pyexchangeserver.store import (
    InboxRule,
    Item,
    OutboundMessage,
    SpecialFolder,
    User,
    create_item,
    session_scope,
    user_by_address,
)
from pyexchangeserver.store.service import folder_by_role
from pyexchangeserver.web.apps.mail import drafts
from pyexchangeserver.web.apps.mail.drafts import DraftData, Person
from pyexchangeserver.web.core.app import DBWORK_KEY
from pyexchangeserver.web.core.dbwork import DbWork
from write_lock_probe import lock_probe

from ..harness import ORIGIN, WebFactory, WebHarness, WebUser
from .helpers import mids_in

CID = "0123456789abcdef0123456789abcdef"
BOB = "bob@example.invalid"
CAROL = "carol@example.invalid"
FAR = "far@example.invalid"
ELSEWHERE = "elsewhere@example.invalid"
NOW = datetime(2026, 10, 29, 12, 0, 0, tzinfo=UTC)
#: A line of a file's base64 (4 to 76 characters of the alphabet, the padding at its end).
ENCODED_LINE = re.compile(rb"[A-Za-z0-9+/]{4,76}={0,2}\r?\n?")
COMPOSE_ROUTES_LOGGER = "pyexchangeserver.web.apps.mail.compose_routes"

#: Two files that are over the lock probe's 256 KiB each, and together just over 1 MiB once base64
#: has added a third: a Send that the large-message slot sizes and the probe sees whole.
FILES = (("one.bin", 520_000), ("two.bin", 520_000))


# --------------------------------------------------------------------------- #
# The page's requests, and what the store holds afterwards
# --------------------------------------------------------------------------- #


def _content(name: str, size: int) -> bytes:
    return random.Random(name).randbytes(size)


async def post(harness, path, data=None, **headers):  # noqa: ANN001, ANN003, ANN201
    token = await harness.csrf_token(harness.client)
    return await harness.client.post(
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


async def draft_with_files(harness, *, files, **fields):  # noqa: ANN001, ANN003, ANN201
    """A saved draft with files, made through the routes: ``(mid, cn)``."""
    saved = await (await post(harness, "/mail/compose/save", form(**fields))).json()
    mid, cn = saved["mid"], saved["cn"]
    for name, size in files:
        token = await harness.csrf_token(harness.client)
        body = FormData()
        body.add_field("compose_id", CID)
        body.add_field("mid", str(mid))
        body.add_field("cn", str(cn))
        body.add_field(
            "file", _content(name, size), filename=name, content_type="application/octet-stream"
        )
        response = await harness.client.post(
            "/mail/compose/attach", data=body, headers={"Origin": ORIGIN, "X-CSRF-Token": token}
        )
        assert response.status == 200, await response.text()
        cn = (await response.json())["cn"]
    return mid, cn


async def send(harness, *, files=(), **fields):  # noqa: ANN001, ANN003, ANN201
    """A Send through the routes, saved first when it has files: ``(status, json)``."""
    if files:
        mid, cn = await draft_with_files(harness, files=files, **fields)
        fields = {**fields, "mid": mid, "cn": cn}
    response = await post(harness, "/mail/compose/send", form(**fields))
    return response.status, await response.json()


async def until(condition: Callable[[], bool], what: str, limit: float = 15.0) -> None:
    deadline = time.monotonic() + limit
    while not condition():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        await asyncio.sleep(0.01)


def add_rule(
    harness: WebHarness,
    user: WebUser,
    actions: list[dict[str, Any]],
    *,
    priority: int = 0,
    stop: bool = False,
) -> None:
    with session_scope(harness.factory) as session:
        session.add(
            InboxRule(
                mailbox_id=user.mailbox_id,
                rule_id=uuid4().hex,
                display_name="rule",
                priority=priority,
                is_enabled=True,
                is_stop=stop,
                conditions_json=json.dumps(
                    {"predicate": "", "conditions_xml": "", "exceptions_xml": ""}
                ),
                actions_json=json.dumps(actions),
            )
        )


def add_template(
    harness: WebHarness, user: WebUser, *, subject: str, body: str, html: bool = False
) -> str:
    """A reply template (a hidden item of the Inbox) and the id a rule names it by."""
    with session_scope(harness.factory) as session:
        inbox = folder_by_role(session, user.mailbox_id, SpecialFolder.INBOX)
        assert inbox is not None
        template = create_item(
            session,
            folder=inbox,
            subject=subject,
            is_associated=True,
            body=body,
            native_body_type=2 if html else 1,
        )
        return encode_item_id(user.mailbox_id, template.mid)


@dataclass(frozen=True)
class Out:
    """One outbound row as plain data."""

    id: int
    state: str
    envelope_from: str
    envelope_to: list[str]
    mime: bytes
    attempts: int
    last_error: str | None
    spec: str | None


def outbound(harness: WebHarness) -> list[Out]:
    with session_scope(harness.factory) as session:
        return [
            Out(
                r.id,
                str(r.state),
                r.envelope_from,
                json.loads(r.envelope_to),
                bytes(r.mime_blob or b""),
                r.attempts,
                r.last_error,
                getattr(r, "compose_spec", None),
            )
            for r in session.scalars(select(OutboundMessage).order_by(OutboundMessage.id))
        ]


def states(harness: WebHarness) -> list[str]:
    return [row.state for row in outbound(harness)]


def inbox_mimes(harness: WebHarness, address: str) -> list[bytes]:
    """The messages in the Inbox of ``address`` (the hidden templates are not among them)."""
    with session_scope(harness.factory) as session:
        user = user_by_address(session, address)
        assert user is not None and user.mailbox is not None
        inbox = folder_by_role(session, user.mailbox.id, SpecialFolder.INBOX)
        assert inbox is not None
        found = session.scalars(
            select(Item)
            .where(Item.folder_id == inbox.id, Item.is_associated.is_(False))
            .order_by(Item.id)
        )
        return [bytes(item.mime_blob or b"") for item in found]


def sent_mimes(harness: WebHarness) -> list[bytes]:
    """The Sent copies of the signed-in user."""
    assert harness.user is not None
    with session_scope(harness.factory) as session:
        sent = folder_by_role(session, harness.user.mailbox_id, SpecialFolder.SENT)
        assert sent is not None
        return [
            bytes(item.mime_blob or b"")
            for item in session.scalars(
                select(Item).where(Item.folder_id == sent.id).order_by(Item.id)
            )
        ]


def make_due(harness: WebHarness) -> None:
    """Age the grace of the ``composing`` rows away, as ten seconds do."""
    with session_scope(harness.factory) as session:
        session.execute(
            update(OutboundMessage)
            .where(OutboundMessage.state == "composing")
            .values(next_attempt_at=datetime.now(UTC) - timedelta(seconds=1))
        )


def bob_forwards(harness: WebHarness) -> WebUser:
    """Bob, a local user whose rule forwards what he gets to another server."""
    bob = harness.add_user(BOB)
    add_rule(harness, bob, [{"forward": [ELSEWHERE]}])
    return bob


# --------------------------------------------------------------------------- #
# 1. The forward is queued when the request returns
# --------------------------------------------------------------------------- #


async def test_a_web_send_to_a_mailbox_whose_rule_forwards_queues_the_forward_before_it_returns(
    mail_web,  # noqa: ANN001
) -> None:
    """Nothing but the Send itself runs: no relay, no later pass. When the request has been
    answered the forward is a message of its own, queued for the relay, from Bob."""
    harness, _mail = mail_web
    bob_forwards(harness)

    status, answer = await send(harness, to=[BOB], subject="Hello Bob", body="<p>Hello Bob</p>")

    assert (status, answer) == (200, {"ok": True, "sent": True})
    forward, own = outbound(harness)
    assert forward.state == "queued" and own.state == "sent"
    assert forward.envelope_from == BOB and forward.envelope_to == [ELSEWHERE]
    assert b"Hello Bob" in forward.mime and forward.mime.startswith(b"From: ")
    assert forward.attempts == 0 and forward.last_error is None
    assert len(inbox_mimes(harness, BOB)) == 1 and len(sent_mimes(harness)) == 1


async def test_two_recipients_whose_rules_forward_each_have_their_forward_composed(
    mail_web,  # noqa: ANN001
) -> None:
    harness, _mail = mail_web
    bob = harness.add_user(BOB)
    carol = harness.add_user(CAROL)
    add_rule(harness, bob, [{"forward": [ELSEWHERE]}])
    add_rule(harness, carol, [{"forwardAsAttachment": [FAR]}])

    status, answer = await send(harness, to=[BOB, CAROL], subject="Both")

    assert (status, answer) == (200, {"ok": True, "sent": True})
    first, second, own = outbound(harness)
    assert [first.state, second.state, own.state] == ["queued", "queued", "sent"]
    assert (first.envelope_from, first.envelope_to) == (BOB, [ELSEWHERE])
    assert (second.envelope_from, second.envelope_to) == (CAROL, [FAR])
    assert b"message/rfc822" in second.mime, "the second is the as-attachment forward"


async def test_a_forward_is_sent_although_a_later_rule_deletes_the_item(
    mail_web,  # noqa: ANN001
) -> None:
    """Rule 1 forwards, rule 2 deletes (``delete_item`` removes the item). The relay composes from
    the stored message, which is then gone: the row would end ``failed`` and the forward would never
    be sent. The engine that composed inside the commit sent it, and so does the web's own step,
    which holds the bytes the delivery stored."""
    harness, _mail = mail_web
    bob = harness.add_user(BOB)
    add_rule(harness, bob, [{"forward": [ELSEWHERE]}], priority=0)
    add_rule(harness, bob, [{"delete": True}], priority=1)

    status, answer = await send(harness, to=[BOB], subject="Gone soon")

    assert (status, answer) == (200, {"ok": True, "sent": True})
    forward, own = outbound(harness)
    assert [forward.state, own.state] == ["queued", "sent"], [
        r.last_error for r in outbound(harness)
    ]
    assert forward.envelope_to == [ELSEWHERE] and b"Gone soon" in forward.mime
    assert inbox_mimes(harness, BOB) == [], "the later rule deleted the item"


# --------------------------------------------------------------------------- #
# 2. What a recipient is sent is what the engine that composed inside the commit sent
# --------------------------------------------------------------------------- #


@pytest.fixture
def frozen(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """What two runs of one Send do not share: the ``Date`` and ``Message-ID`` the wire message is
    stamped with, and the boundary the standard library draws at random for a multipart message
    (here a function of the text it separates, so that the order of the draws does not matter; of
    that text but for the lines of encoded files, which the lean composer does not hand the
    generator: a composer chooses the boundary against the message with a short placeholder in
    each file's place, and writes the file's base64 there after)."""

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return NOW

    def boundary(cls: type, text: str | bytes | None = None) -> str:
        data = text if isinstance(text, bytes) else (text or "").encode("utf-8", "surrogateescape")
        lines = [
            line for line in data.splitlines(keepends=True) if not ENCODED_LINE.fullmatch(line)
        ]
        return "=" * 15 + hashlib.sha256(b"".join(lines)).hexdigest()[:24] + "=="

    monkeypatch.setattr(submission, "datetime", FixedDatetime)
    monkeypatch.setattr(submission, "make_msgid", lambda domain=None, **_: f"<frozen@{domain}>")
    monkeypatch.setattr(Generator, "_make_boundary", classmethod(boundary))
    yield


@dataclass
class Case:
    """One Send to Bob, and the rules that fire on it (``rules`` gives the actions of each rule, in
    priority order, once the world has Bob in it)."""

    rules: Callable[[WebHarness, WebUser], list[list[dict[str, Any]]]]
    files: tuple[tuple[str, int], ...] = ()
    body: str = "<p>Hello Bob</p>"
    subject: str = "Hello"
    #: The states of the outbound rows the Send leaves, in order (the Send's own is last).
    states: tuple[str, ...] = ("queued", "sent")


def _forward(*targets: str) -> Callable[[WebHarness, WebUser], list[list[dict[str, Any]]]]:
    return lambda _h, _u: [[{"forward": list(targets)}]]


def _as_attachment(*targets: str) -> Callable[[WebHarness, WebUser], list[list[dict[str, Any]]]]:
    return lambda _h, _u: [[{"forwardAsAttachment": list(targets)}]]


def _reply(*, html: bool) -> Callable[[WebHarness, WebUser], list[list[dict[str, Any]]]]:
    def rules(harness: WebHarness, bob: WebUser) -> list[list[dict[str, Any]]]:
        template = add_template(
            harness,
            bob,
            subject="Ré: away ☃" if html else "Away",
            body="<p>Back <b>Monday</b>.</p>" if html else "I am away until Monday.\n",
            html=html,
        )
        return [[{"replyWithMessage": template}]]

    return rules


CORPUS: dict[str, Case] = {
    "forward, plain": Case(_forward(ELSEWHERE)),
    "forward, html with a file": Case(
        _forward(ELSEWHERE),
        files=(("report.bin", 40_000),),
        body="<p>See <b>the file</b> and <i>café ☃</i></p><ul><li>one</li><li>two</li></ul>",
        subject="Report ☃",
    ),
    "forward, to a local mailbox and a remote one": Case(_forward(CAROL, ELSEWHERE)),
    "forward as attachment, plain": Case(_as_attachment(ELSEWHERE)),
    "forward as attachment, with a file": Case(
        _as_attachment(ELSEWHERE), files=(("report.bin", 40_000),)
    ),
    "reply, plain template": Case(_reply(html=False), states=("sent", "sent")),
    "reply, html template with a non-ASCII subject": Case(
        _reply(html=True), states=("sent", "sent")
    ),
    "a forward, and a later rule deletes the item": Case(
        lambda _h, _u: [[{"forward": [ELSEWHERE]}], [{"delete": True}]]
    ),
}


@dataclass(frozen=True)
class Seen:
    """What recipients are sent: the answer, each outbound row (what the relay will send) and what
    was filed in each local Inbox and in the sender's Sent folder."""

    answer: tuple[int, dict[str, Any]]
    outbound: list[tuple[str, str, tuple[str, ...], bytes]]
    inboxes: dict[str, list[bytes]]
    sent: list[bytes]


def _digest_seen(seen: Seen) -> str:
    """A short digest of what recipients were sent and what the client was answered, without what
    differs from one run to the next: signature values, times and the random ids some builders
    mint."""

    def stable(blob: bytes) -> bytes:
        blob = re.sub(rb"\bb=(?:[A-Za-z0-9+/=]|\r\n[ \t])+", b"b=SIGNATURE", blob)
        blob = re.sub(rb"\bt=\d+", b"t=TIME", blob)
        blob = re.sub(rb"=+\d{15,}==", b"=BOUNDARY==", blob)
        return re.sub(rb"[0-9a-f]{32}", b"UUID", blob)

    flat = (
        seen.answer,
        [(*r[:3], stable(r[3])) for r in seen.outbound],
        {a: [stable(m) for m in ms] for a, ms in seen.inboxes.items()},
        [stable(m) for m in seen.sent],
    )
    return hashlib.sha256(repr(flat).encode()).hexdigest()[:24]


async def run_the_send(harness: WebHarness, case: Case) -> Seen:
    """``case`` through the routes, with the engine as it is."""
    assert harness.user is not None
    bob = harness.add_user(BOB)
    harness.add_user(CAROL)
    for priority, actions in enumerate(case.rules(harness, bob)):
        add_rule(harness, bob, actions, priority=priority)
    answer = await send(harness, files=case.files, to=[BOB], subject=case.subject, body=case.body)
    return Seen(
        answer,
        [(r.state, r.envelope_from, tuple(r.envelope_to), r.mime) for r in outbound(harness)],
        {a: inbox_mimes(harness, a) for a in (harness.user.address, BOB, CAROL)},
        sent_mimes(harness),
    )


#: case name -> the digest of what a web Send made of the case with the engine that composed and
#: submitted inside the commit: the answer, the outbound rows, the
#: local Inboxes and Sent. Recorded 2026-11-07 from the verbatim copy of that engine, which this
#: test used to run in a second world beside the new one.
GOLDEN_SENT: dict[str, str] = {
    "forward, plain": "35b68ec6e2b4b36eb342cd36",
    "forward, html with a file": "871940677035993f327e28bb",
    "forward, to a local mailbox and a remote one": "55671936542b7d16966ca27b",
    "forward as attachment, plain": "8444da0b80c0f6e5cd395ea5",
    "forward as attachment, with a file": "674b980f746cd1c9da89e7b6",
    "reply, plain template": "17ac83c5ee095999bbbe6cd3",
    "reply, html template with a non-ASCII subject": "10901c18b457be7abc0e0168",
    "a forward, and a later rule deletes the item": "a7c0cee1f1db7eb660b9196c",
}


@pytest.mark.parametrize("name", list(CORPUS))
async def test_what_a_web_send_makes_of_a_rule_send_is_what_the_code_before_sent(
    make_web: WebFactory,
    frozen: None,
    name: str,
) -> None:
    """The Send through the routes with the engine as it is (the commit records the send and the
    web composes it after) makes the answer, the rows in their states with the envelopes and bytes,
    and the copies in the local Inboxes and in Sent, that the engine composing inside the commit
    made (``GOLDEN_SENT``, a digest for each case)."""
    case = CORPUS[name]
    new = await run_the_send(await make_web(), case)

    assert new.answer == (200, {"ok": True, "sent": True})
    assert tuple(row[0] for row in new.outbound) == case.states, "the case sends what it should"
    assert new.outbound[0][1] == BOB, "the first row is Bob's rule send, not the Send's own"
    assert _digest_seen(new) == GOLDEN_SENT[name], f"{name}: {_digest_seen(new)}"


# --------------------------------------------------------------------------- #
# 3. The lock
# --------------------------------------------------------------------------- #


def spy_commit(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, float]]:
    """``(thread, time)`` of every return of the commit of a Send (inside its transaction)."""
    real = drafts.commit_web_send
    returned: list[tuple[int, float]] = []

    def spy(*args: Any, **kwargs: Any) -> Any:
        outcome = real(*args, **kwargs)
        returned.append((threading.get_ident(), time.monotonic()))
        return outcome

    monkeypatch.setattr(drafts, "commit_web_send", spy)
    return returned


async def test_a_web_send_whose_rule_forwards_runs_nothing_large_inside_a_write_transaction(
    mail_web,  # noqa: ANN001
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Send of ~1 MiB of files to Bob, whose rule forwards it: the forward's parse and
    serialization, the Send's own work, the plain-text part, the envelope, the wire copy and its
    reading all run with no write transaction open, and the forward's composition begins after the
    commit of the Send, on a thread that holds no transaction."""
    harness, _mail = mail_web
    bob_forwards(harness)
    mid, cn = await draft_with_files(harness, to=[BOB], subject="Photos", files=FILES)
    returned = spy_commit(monkeypatch)
    began: list[tuple[str, float, bool]] = []

    def watching(name: str, original: Callable[..., Any]) -> Callable[..., Any]:
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            began.append((name, time.monotonic(), probe.write_transaction_open()))
            return original(*args, **kwargs)

        return wrapper

    with lock_probe() as probe:
        for name in ("_build_forward_inline", "_build_forward_as_attachment"):
            monkeypatch.setattr(engine_module, name, watching(name, getattr(engine_module, name)))
        status, answer = await send(harness, mid=mid, cn=cn, to=[BOB], subject="Photos")

    assert (status, answer) == (200, {"ok": True, "sent": True})
    probe.assert_nothing_inside_lock()
    assert [name for name, _, _ in began] == ["_build_forward_inline"], "the forward was composed"
    assert states(harness) == ["queued", "sent"]
    ((thread, returned_at),) = returned
    commit = next(
        txn
        for txn in probe.transactions
        if txn.thread == thread
        and txn.acquired_at <= returned_at
        and (txn.released_at is None or txn.released_at >= returned_at)
    )
    assert commit.released_at is not None
    for name, at, inside in began:
        assert not inside, f"{name} ran while its thread held a write transaction"
        assert at >= commit.released_at, f"{name} began before the Send's commit ended"


# --------------------------------------------------------------------------- #
# 4. The large-message slot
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

    def waits(self) -> list[str]:
        return [line for line in self.lines if "waits for a large-send slot" in line]

    def got_a_slot(self) -> bool:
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


@dataclass(frozen=True)
class Ask:
    size: int
    wait: bool
    thread: int


def watch_slots(monkeypatch: pytest.MonkeyPatch) -> list[Ask]:
    """Every slot the keeper is asked for: the size, whether the asker would wait, and who asked."""
    asks: list[Ask] = []
    keeper = submission._keeper  # noqa: SLF001
    take = keeper.take
    take_on_the_loop = keeper.take_on_the_loop

    def watched(size: int, *, wait: bool) -> bool:
        asks.append(Ask(size, wait, threading.get_ident()))
        return take(size, wait=wait)

    async def watched_on_the_loop(size: int) -> bool:
        # (a request waits for its slot on the event loop, which asks in the loop's thread: the
        # same ask, waiting)
        asks.append(Ask(size, True, threading.get_ident()))
        return await take_on_the_loop(size)

    monkeypatch.setattr(keeper, "take", watched)
    monkeypatch.setattr(keeper, "take_on_the_loop", watched_on_the_loop)
    return asks


async def test_a_large_sends_rule_forward_takes_no_slot_of_its_own(
    mail_web,  # noqa: ANN001
    small_slots: SlotLog,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The one slot there is is the Send's own (taken before its preparation, held through the
    commit). The thread that composes its forward counts as inside it (``admitting``): the keeper is
    asked once, by the Send, and nothing waits for a slot that its own Send holds."""
    harness, _mail = mail_web
    bob_forwards(harness)
    mid, cn = await draft_with_files(
        harness, to=[BOB], subject="Photos", files=(("p.bin", 40_000),)
    )
    asks = watch_slots(monkeypatch)

    status, answer = await send(harness, mid=mid, cn=cn, to=[BOB], subject="Photos")

    assert (status, answer) == (200, {"ok": True, "sent": True})
    assert states(harness) == ["queued", "sent"], "the forward was composed"
    assert len(asks) == 1 and asks[0].wait is True, "only the Send's own ask, waiting"
    assert small_slots.waits() == []
    assert small_slots.got_a_slot(), "the Send gave its slot back"


async def test_the_sends_slot_is_held_while_its_forward_is_composed(
    mail_web,  # noqa: ANN001
    small_slots: SlotLog,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The forward of a large Send is composed under the Send's slot, which is given back only when
    the request ends: while the builder runs a second large message finds no free slot."""
    harness, _mail = mail_web
    bob_forwards(harness)
    mid, cn = await draft_with_files(
        harness, to=[BOB], subject="Photos", files=(("p.bin", 40_000),)
    )
    during: list[str] = []
    real = engine_module._build_forward_inline  # noqa: SLF001

    def building(*args: Any, **kwargs: Any) -> bytes:
        during.append("free" if small_slots.got_a_slot() else "taken")
        return real(*args, **kwargs)

    monkeypatch.setattr(engine_module, "_build_forward_inline", building)

    status, _answer = await send(harness, mid=mid, cn=cn, to=[BOB], subject="Photos")

    assert status == 200 and during == ["taken"], during
    assert small_slots.got_a_slot(), "the slot was given back when the request was over"


async def test_a_small_sends_large_forward_waits_for_a_slot_outside_any_transaction(
    mail_web,  # noqa: ANN001
    small_slots: SlotLog,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Send under the large size holds no slot, but its inline forward is a third larger (the
    text is encoded again) and may not be: it takes a slot of its own, waiting for it on the event
    loop (no worker is held, and no write transaction is open: another writer goes through
    meanwhile), and the request is answered once the forward is composed."""
    monkeypatch.setattr(submission, "LARGE_SEND_WAIT", 30.0)
    harness, mail = mail_web
    bob_forwards(harness)
    mid, cn = await draft_with_files(
        harness, to=[BOB], subject="Almost large", files=(("p.bin", 18_000),)
    )
    asks = watch_slots(monkeypatch)
    inside, release = threading.Event(), threading.Event()

    def hold() -> None:
        with submission.large_message_slot(31_000):
            inside.set()
            release.wait(60)

    holding = threading.Thread(target=hold, daemon=True)
    holding.start()
    assert inside.wait(10)
    asks.clear()

    def another_writer() -> None:
        mail.new_folder("Written meanwhile")

    with lock_probe() as probe:
        sending = asyncio.create_task(
            post(
                harness,
                "/mail/compose/send",
                form(mid=mid, cn=cn, to=[BOB], subject="Almost large"),
            )
        )
        try:
            await until(lambda: bool(small_slots.waits()), "the forward to wait for a slot", 30)
            (ask,) = asks
            assert ask.wait is True
            assert not sending.done(), "the request was answered before its forward was composed"
            assert states(harness) == ["composing", "sent"], "committed, and the forward waits"
            assert not probe.write_transaction_open(ask.thread)
            began = time.monotonic()
            await asyncio.to_thread(another_writer)
            assert time.monotonic() - began < 4.0, "another writer was held up by the waiting send"
        finally:
            release.set()
        response = await sending
    holding.join(30)

    assert response.status == 200 and (await response.json()) == {"ok": True, "sent": True}
    assert states(harness) == ["queued", "sent"]
    (message,) = inbox_mimes(harness, BOB)
    assert len(message) < 30_000 <= len(message) + len(message) // 3, "the regime this test is for"


# --------------------------------------------------------------------------- #
# 5. When the step fails, and when there is nothing to compose
# --------------------------------------------------------------------------- #


async def test_a_composing_step_that_raises_leaves_the_answer_and_rows_as_they_are(
    mail_web,  # noqa: ANN001
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The Send has committed: whatever the step does, the client is told what it was always told
    and the rows the commit made are there. The forward stays a ``composing`` row, which the
    relay's next pass composes once its grace has passed."""
    from pyexchangeserver.pendingsend import compose_stored_send, due_pending_ids

    caplog.set_level(logging.INFO, logger=COMPOSE_ROUTES_LOGGER)
    harness, mail = mail_web
    bob_forwards(harness)

    def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("the composing step failed (a test)")

    monkeypatch.setattr(drafts, "compose_recorded_sends", boom)

    status, answer = await send(harness, to=[BOB], subject="Hello Bob")

    assert (status, answer) == (200, {"ok": True, "sent": True})
    forward, own = outbound(harness)
    assert (forward.state, own.state) == ("composing", "sent")
    assert forward.attempts == 0 and forward.last_error is None and forward.spec is not None
    assert forward.mime == b"" and forward.envelope_to == []
    assert len(inbox_mimes(harness, BOB)) == 1 and len(sent_mimes(harness)) == 1
    assert mids_in(mail, SpecialFolder.DRAFTS) == []
    logged = [r for r in caplog.records if r.name == COMPOSE_ROUTES_LOGGER and r.exc_info]
    assert logged, "the failure is logged, with its traceback"

    make_due(harness)
    for row_id in due_pending_ids(harness.read_factory, 10):
        assert compose_stored_send(harness.factory, harness.read_factory, row_id)
    forward, _own = outbound(harness)
    assert forward.state == "queued" and forward.envelope_to == [ELSEWHERE]


async def test_a_composing_step_that_raises_still_gives_the_sends_slot_back(
    mail_web,  # noqa: ANN001
    small_slots: SlotLog,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness, _mail = mail_web
    bob_forwards(harness)
    mid, cn = await draft_with_files(
        harness, to=[BOB], subject="Photos", files=(("p.bin", 40_000),)
    )

    def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("the composing step failed (a test)")

    monkeypatch.setattr(drafts, "compose_recorded_sends", boom)

    status, answer = await send(harness, mid=mid, cn=cn, to=[BOB], subject="Photos")

    assert (status, answer) == (200, {"ok": True, "sent": True})
    assert small_slots.got_a_slot(), "a leaked slot would keep every later large send waiting"


async def test_a_forward_that_cannot_be_composed_does_not_change_the_sends_answer(
    mail_web,  # noqa: ANN001
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The builders raise: the row ends ``failed`` with the reason, nothing is sent for it, and
    the Send is answered and stored as ever (when composing happened inside the commit, this
    rolled back the rules pass)."""
    harness, _mail = mail_web
    bob_forwards(harness)

    def boom(*args: Any, **kwargs: Any) -> bytes:
        raise RuntimeError("no forward can be made (a test)")

    monkeypatch.setattr(engine_module, "_build_forward_inline", boom)

    status, answer = await send(harness, to=[BOB], subject="Hello Bob")

    assert (status, answer) == (200, {"ok": True, "sent": True})
    forward, own = outbound(harness)
    assert (forward.state, own.state) == ("failed", "sent")
    assert forward.last_error == "composing failed (RuntimeError)"
    assert forward.mime == b""
    assert len(inbox_mimes(harness, BOB)) == 1


class Composing:
    """Whether anything composed what a commit recorded: the web's step, or a call of ``settle``
    for it. (``settle`` also runs the steps that read a draft after its large-message slot is
    taken: only the call that is given the composing step counts.)"""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls: list[str] = []

        def step(*a: Any, **k: Any) -> None:
            self.calls.append("step")

        monkeypatch.setattr(drafts, "compose_recorded_sends", step, raising=False)
        real = getattr(DbWork, "settle", None)

        async def settle(dbwork: DbWork, *args: Any, **kwargs: Any) -> Any:
            if args and args[0] is step:
                self.calls.append("settle")
            assert real is not None
            return await real(dbwork, *args, **kwargs)

        monkeypatch.setattr(DbWork, "settle", settle, raising=False)


async def test_a_send_whose_commit_fails_composes_nothing(
    mail_web,  # noqa: ANN001
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The commit recorded the forward and then failed: the transaction rolls back, taking the row
    with it, and the step never sees a send to compose."""
    harness, mail = mail_web
    bob_forwards(harness)
    mid, cn = await draft_with_files(harness, to=[BOB], subject="Hello", files=())
    composing = Composing(monkeypatch)
    real = drafts.commit_web_send

    def commit_then_fail(*args: Any, **kwargs: Any) -> Any:
        real(*args, **kwargs)
        raise RuntimeError("the commit failed (a test)")

    monkeypatch.setattr(drafts, "commit_web_send", commit_then_fail)

    response = await post(harness, "/mail/compose/send", form(mid=mid, cn=cn, to=[BOB]))

    assert response.status == 500
    assert composing.calls == []
    assert outbound(harness) == [] and sent_mimes(harness) == []
    assert inbox_mimes(harness, BOB) == [] and len(mids_in(mail, SpecialFolder.DRAFTS)) == 1


async def test_a_send_that_conflicts_or_finds_its_draft_gone_composes_nothing(
    mail_web,  # noqa: ANN001
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness, mail = mail_web
    bob_forwards(harness)
    mid, cn = await draft_with_files(harness, to=[BOB], subject="Hello", files=())
    composing = Composing(monkeypatch)

    conflict = await post(harness, "/mail/compose/send", form(mid=mid, cn=cn + 5, to=[BOB]))
    assert conflict.status == 409 and (await conflict.json())["conflict"] is True

    def delete_elsewhere() -> None:
        with session_scope(harness.factory) as session:
            assert drafts.discard_draft(session, mail.mailbox_id, mid)

    real = drafts.read_send

    def read_then_delete(*args: Any, **kwargs: Any) -> Any:
        facts = real(*args, **kwargs)
        delete_elsewhere()
        return facts

    monkeypatch.setattr(drafts, "read_send", read_then_delete)
    gone = await post(harness, "/mail/compose/send", form(mid=mid, cn=cn, to=[BOB]))
    assert gone.status == 410 and (await gone.json()) == {"gone": True}

    assert composing.calls == []
    assert outbound(harness) == [] and inbox_mimes(harness, BOB) == []


# --------------------------------------------------------------------------- #
# 6. The steps on their own
# --------------------------------------------------------------------------- #


async def test_settle_runs_a_step_that_makes_its_own_transactions_on_the_web_pool(
    make_web: WebFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``read`` hands a read-only session, ``write`` a write transaction, ``compute`` nothing: a
    step that must hold no session while it works, and makes short ones of its own between, is
    handed the two session factories. It runs on the web's own pool and takes its turn of the
    per-key in-flight limit; what it raises reaches the caller."""
    harness = await make_web()
    dbwork = harness.app[DBWORK_KEY]
    keys: list[Any] = []
    real = DbWork._run  # noqa: SLF001

    def spy(self: DbWork, key: Any, call: Callable[[], Any]) -> Any:
        keys.append(key)
        return real(self, key, call)

    monkeypatch.setattr(DbWork, "_run", spy)
    seen: dict[str, Any] = {}

    def step(factory: Any, read_factory: Any, number: int) -> int:
        assert harness.user is not None
        seen["thread"] = threading.current_thread().name
        seen["factories"] = (factory, read_factory)
        with session_scope(factory) as session:  # (a write transaction of its own)
            user = session.get(User, harness.user.user_id)
            assert user is not None
            user.display_name = "Written by the step"
        with read_factory() as session:  # (and a read-only one)
            seen["read"] = session.get(User, harness.user.user_id).display_name  # type: ignore[union-attr]
        return number * 2

    assert await dbwork.settle(step, 21, key="a browser") == 42

    assert seen["thread"].startswith("web-db"), "it ran on the web's own pool"
    assert seen["factories"] == (harness.factory, harness.read_factory)
    assert seen["read"] == "Written by the step"
    assert keys == ["a browser"], "one call, in its browser's turn"

    def fail(factory: Any, read_factory: Any) -> None:
        raise RuntimeError("the step failed (a test)")

    with pytest.raises(RuntimeError, match="the step failed"):
        await dbwork.settle(fail, key="a browser")


def test_the_outcome_carries_the_recorded_sends_without_saying_so() -> None:
    """The answer a Send gives is made of ``status``, ``error`` and ``change_number``; what the
    commit recorded rides along and is neither compared nor shown (it holds the message)."""
    from pyexchangeserver.pendingsend import (
        ComposeSpec,
        HeldFacts,
        PendingAction,
        PendingSend,
    )

    send = PendingSend(
        7,
        ComposeSpec(PendingAction.FORWARD, ("x@example.invalid",), 1, "token"),
        HeldFacts("bob@example.invalid", b"Subject: a secret subject\r\n\r\nbody\r\n"),
    )

    carrying = drafts.SendOutcome("sent", recorded=(send,))

    assert carrying.recorded == (send,)
    assert carrying == drafts.SendOutcome("sent")
    assert "secret" not in repr(carrying) and "recorded" not in repr(carrying)
    assert drafts.SendOutcome("gone").recorded == ()


async def test_the_in_line_send_draft_leaves_the_sends_it_recorded_on_the_session(
    mail_web,  # noqa: ANN001
) -> None:
    """``send_draft`` runs every phase on the caller's session, and the caller commits: as for any
    delivery, the sends its rules recorded are noted on that session for the caller to compose
    after the commit (``compose_pending_sends``), and the outcome carries them too."""
    from pyexchangeserver.pendingsend import compose_pending_sends

    harness, mail = mail_web
    bob_forwards(harness)
    data = DraftData(
        compose_id=CID,
        sender="",
        to=(Person("", BOB),),
        cc=(),
        bcc=(),
        subject="In line",
        body=drafts.clean_body("<p>In line</p>"),
    )
    with session_scope(harness.factory) as session:
        saved = drafts.save_draft(
            session, mail.mailbox_id, mail.user_id, data, mid=None, change_number=None
        )
    assert saved.status == "ok" and saved.mid is not None

    with session_scope(harness.factory) as session:
        outcome = drafts.send_draft(
            session, mail.mailbox_id, mail.user_id, data, mid=saved.mid, change_number=None
        )
    assert outcome.status == "sent" and len(outcome.recorded) == 1
    assert states(harness) == ["composing", "sent"]

    compose_pending_sends(harness.factory, session)

    assert states(harness) == ["queued", "sent"]


async def test_a_second_press_of_the_same_send_is_answered_already_and_composes_nothing_twice(
    mail_web,  # noqa: ANN001
) -> None:
    """One compose is sent by one request at a time, composing of its rule sends included: a
    second press waits for the first and is answered ``already``; the forward is made once."""
    harness, _mail = mail_web
    bob_forwards(harness)
    mid, cn = await draft_with_files(harness, to=[BOB], subject="Once", files=(("p.bin", 20_000),))

    first, second = await asyncio.gather(
        post(harness, "/mail/compose/send", form(mid=mid, cn=cn, to=[BOB], subject="Once")),
        post(harness, "/mail/compose/send", form(mid=mid, cn=cn, to=[BOB], subject="Once")),
    )

    assert (first.status, second.status) == (200, 200)
    assert states(harness) == ["queued", "sent"], "one forward, one Send"
    assert len(sent_mimes(harness)) == 1
