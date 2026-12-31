"""Delivery-time inbox rules — store plumbing + the engine.

Item 04 lifts a store-level category upsert (``set_categories``) beside the
other sanctioned item mutators so the rules engine can categorize without
reaching into the EAS layer (``delivery.py`` deliberately never imports
``eas/``). The ``CATEGORIES_KEY``/``PT_UNICODE`` constants moved store-side
(``store/constants.py``, single source of truth) and are re-imported by
``eas/dataclasses/email.py`` — a diverged literal would silently split EAS-set
and rule-set categories onto different ``prop_key`` rows.

Item 05 is the delivery-time engine (:mod:`pyexchangeserver.rules.engine`),
exercised here through the real :func:`~pyexchangeserver.delivery.deliver`
seam: each first-cut action, the ``(priority ASC, id ASC)`` evaluation order,
StopProcessingRules, the meeting-class ordering fence, ``hooks=False`` loop
safety, the pinned MarkAsRead-before-Move reorder, and the two
independent-savepoint isolation guards against the OOF engine.

Forward/forwardAsAttachment execution: a matching rule resends the
delivered message FROM the mailbox owner via
:func:`pyexchangeserver.smtp.submission.submit`, exercised below through the
same ``deliver()`` seam — the outbound ``OutboundMessage`` row for an external
target, the ``message/rfc822`` attachment shape, attachment survival on an
inline forward, and the three independent loop guards (self-loop,
reflect-back-to-sender, Auto-Submitted) plus the ``local_delivery_hooks=False``
no-cascade guard on a local target.

RedirectToRecipients: unlike forward, the original message is
resent VERBATIM (From/headers/body untouched — only ``Auto-Submitted`` is
added) with the envelope MAIL FROM rewritten via SRS
(:func:`pyexchangeserver.smtp.srs.srs_forward`) so a downstream bounce comes
back here, SPF-aligned, and decodes to the original sender. Exercised below
via ``deliver(..., config=Config(srs_secret=..., srs_domain=...))`` — the
``config`` parameter threaded onto ``deliver()``/``maybe_apply_rules`` —
with the SAME loop guards as forward, plus: no config (or a
config with SRS unset) means a matching redirect action is skipped, never
fired with an unrewritten envelope sender.

ServerReplyWithMessage: a matching rule composes a brand-new
message FROM the mailbox owner (SPF/DKIM-aligned, like forward, no SRS
needed) TO the original sender, sourcing subject/body from a stored
reply-TEMPLATE FAI item the rule's ``t:ItemIdType`` names — NOT the delivered
item's own subject/body. Because this is a genuine autoresponder (a
manufactured new message, not a resend), loop safety reuses the FULL
six-guard [RFC 3834] chain (:func:`pyexchangeserver.oof._suppresses_auto_reply`)
rather than forward's narrower two-guard check — exercised below via a
Precedence: bulk message, which forward would still forward but
ServerReplyWithMessage must suppress. Also never replies to self (From
resolving to the mailbox owner) and defensively skips — no
``OutboundMessage`` at all — when the template Id does not resolve or the
template has neither subject nor body.
"""

from __future__ import annotations

import json
import logging
import subprocess
import sys
import textwrap
from email import message_from_bytes
from email.message import EmailMessage, Message
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.config import Config
from pyexchangeserver.content.imip import Party, build_meeting_email, build_vcalendar
from pyexchangeserver.delivery import deliver
from pyexchangeserver.ews.items import encode_item_id
from pyexchangeserver.rules.engine import _stamp_auto_submitted
from pyexchangeserver.smtp.srs import is_srs, srs_reverse
from pyexchangeserver.smtp.submission import prepare_submission
from pyexchangeserver.store import (
    Folder,
    InboxRule,
    Item,
    ItemProperty,
    ItemTombstone,
    Mailbox,
    OofReplyLog,
    OofSettings,
    OofState,
    OutboundMessage,
    SpecialFolder,
    create_db_engine,
    create_item,
    create_session_factory,
    create_user,
    current_watermark,
    init_schema,
    session_scope,
)
from pyexchangeserver.store.constants import CATEGORIES_KEY, PT_UNICODE
from pyexchangeserver.store.service import create_folder, folder_by_role, set_categories
from pyexchangeserver.store.sync import ChangeKind, sync_folder_items
from raw_fields import AMAZON_SES_ID, MICROSOFT_365_ID, raw_fields
from rule_sends import settle_rule_sends


@pytest.fixture
def factory(tmp_path: Path) -> sessionmaker[Session]:
    """One store with two provisioned users: alice is every test's mailbox
    under test; bob is the forward-target mailbox for the forward local-delivery/
    no-cascade tests."""
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'rules.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw", display_name="Alice Example")
        create_user(session, "bob@example.com", "pw", display_name="Bob Example")
    return factory


def _seed_inbox_item(session: Session) -> Item:
    mailbox = session.execute(
        select(Mailbox).where(Mailbox.owner.has(primary_address="alice@example.com"))
    ).scalar_one()
    inbox = folder_by_role(session, mailbox.id, SpecialFolder.INBOX)
    assert inbox is not None
    return create_item(session, folder=inbox, subject="hello")


def _category_rows(session: Session, item_id: int) -> list[ItemProperty]:
    return list(
        session.execute(
            select(ItemProperty).where(
                ItemProperty.item_id == item_id, ItemProperty.prop_key == CATEGORIES_KEY
            )
        ).scalars()
    )


def test_set_categories_upserts_property(factory: sessionmaker[Session]) -> None:
    """Set writes ONE row; re-set replaces (no duplicate); empty list removes."""
    with session_scope(factory) as session:
        item = _seed_inbox_item(session)
        item_id = item.id

        set_categories(session, item, ["Red", "Blue"])
        rows = _category_rows(session, item_id)
        assert len(rows) == 1
        assert rows[0].prop_key == CATEGORIES_KEY
        assert rows[0].prop_type == PT_UNICODE
        assert json.loads(rows[0].value_text or "") == ["Red", "Blue"]
        cn_after_set = item.change_number
        assert cn_after_set > item.added_to_folder_cn  # mutation stamped a change number

        # Re-set replaces the value in place — still exactly one row.
        set_categories(session, item, ["Green"])
        rows = _category_rows(session, item_id)
        assert len(rows) == 1
        assert json.loads(rows[0].value_text or "") == ["Green"]

        # Empty list removes the row entirely.
        set_categories(session, item, [])
        assert _category_rows(session, item_id) == []

        # Removing again is a no-op (no phantom row, no error).
        set_categories(session, item, [])
        assert _category_rows(session, item_id) == []

    # The EAS serializer addresses the SAME row: its re-imported key is the
    # store constant (single source of truth — no diverged literal).
    from pyexchangeserver.eas.dataclasses import email as eas_email

    assert eas_email.CATEGORIES_KEY == CATEGORIES_KEY
    assert eas_email.PT_UNICODE == PT_UNICODE


def test_set_categories_no_eas_import() -> None:
    """Import-guard: the helper's module never (transitively) imports the EAS layer.

    Runs in a fresh interpreter — this test process has already imported
    ``pyexchangeserver.eas`` itself, so an in-process ``sys.modules`` check
    would be meaningless.
    """
    code = (
        "import sys\n"
        "import pyexchangeserver.store.service  # noqa: F401\n"
        "bad = sorted(\n"
        "    m for m in sys.modules\n"
        "    if m == 'pyexchangeserver.eas' or m.startswith('pyexchangeserver.eas.')\n"
        ")\n"
        "sys.stdout.write(repr(bad))\n"
        "sys.exit(1 if bad else 0)\n"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, (
        f"store.service pulled in the EAS layer: {proc.stdout} {proc.stderr}"
    )


def test_content_headers_has_no_subsystem_import() -> None:
    """Import-guard for the actual invariant the redirect fix depends on.

    ``pyexchangeserver.rules.engine`` as a WHOLE module already transitively
    touches ``eas/`` today via ``ews.aqs``/``ews.items`` (unrelated to this
    fix, and not a claim the module docstring's allowlist makes — it lists
    ``smtp.submission``/``compose``/``content.mime`` as "fine", conspicuously
    NOT ``ews.aqs``/``ews.items``), so a blanket "rules.engine never imports
    eas" guard would be false and is not the property being protected here.

    The property that IS load-bearing for the redirect fix is narrower:
    :mod:`pyexchangeserver.content.headers` (where the shared, byte-
    preserving RFC 5322 header primitives now live, see that module's
    docstring) must stay a subsystem-free leaf — no ``eas/``, ``ews/``, or
    ``smtp/`` import of its own — so that BOTH ``smtp/inbound.py`` and this
    module can depend on it without either pulling the other's dependency
    tree along. Runs in a fresh interpreter, same rationale as
    ``test_set_categories_no_eas_import`` above: this test process has
    already imported all of those packages itself, so an in-process
    ``sys.modules`` check would be meaningless.
    """
    code = (
        "import sys\n"
        "import pyexchangeserver.content.headers  # noqa: F401\n"
        "bad = sorted(\n"
        "    m for m in sys.modules\n"
        "    if m.startswith('pyexchangeserver.eas')\n"
        "    or m.startswith('pyexchangeserver.ews')\n"
        "    or m.startswith('pyexchangeserver.smtp')\n"
        ")\n"
        "sys.stdout.write(repr(bad))\n"
        "sys.exit(1 if bad else 0)\n"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, (
        f"content.headers pulled in a subsystem package: {proc.stdout} {proc.stderr}"
    )


def test_meetinganswers_has_no_protocol_or_web_import() -> None:
    """Import-guard: the shared answering path pulls in no ``eas``, ``ews`` or ``web``
    package, so all three front-ends can call it without a load-order cycle. Fresh interpreter,
    like the guards above: this process has already imported all of them."""
    code = (
        "import sys\n"
        "import pyexchangeserver.meetinganswers  # noqa: F401\n"
        "bad = sorted(\n"
        "    m for m in sys.modules\n"
        "    if m.startswith('pyexchangeserver.eas')\n"
        "    or m.startswith('pyexchangeserver.ews')\n"
        "    or m.startswith('pyexchangeserver.web')\n"
        ")\n"
        "sys.stdout.write(repr(bad))\n"
        "sys.exit(1 if bad else 0)\n"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, (
        f"meetinganswers pulled in a protocol or web package: {proc.stdout} {proc.stderr}"
    )


# --------------------------------------------------------------------------- #
# Item 05 — the delivery-time engine, driven through the real deliver() seam
# --------------------------------------------------------------------------- #

OWNER = "alice@example.com"
SENDER = "carol@remote.example"


def _mailbox(session: Session) -> Mailbox:
    return session.execute(
        select(Mailbox).where(Mailbox.owner.has(primary_address=OWNER))
    ).scalar_one()


def _inbox(session: Session, mailbox: Mailbox) -> Folder:
    inbox = folder_by_role(session, mailbox.id, SpecialFolder.INBOX)
    assert inbox is not None
    return inbox


def _add_rule(
    session: Session,
    mailbox: Mailbox,
    *,
    actions: list[dict[str, object]],
    predicate: str = "",
    priority: int = 0,
    enabled: bool = True,
    stop: bool = False,
    name: str = "rule",
) -> InboxRule:
    """Seed one stored rule in the exact shape the UpdateInboxRules write path
    persists: an AQS predicate *string* in the conditions envelope (an empty
    predicate is match-all) and the executor's action list."""
    rule = InboxRule(
        mailbox_id=mailbox.id,
        rule_id=uuid4().hex,
        display_name=name,
        priority=priority,
        is_enabled=enabled,
        is_stop=stop,
        conditions_json=json.dumps(
            {"predicate": predicate, "conditions_xml": "", "exceptions_xml": ""}
        ),
        actions_json=json.dumps(actions),
    )
    session.add(rule)
    session.flush()
    return rule


def _mail(
    *,
    sender: str = SENDER,
    to: str = OWNER,
    subject: str = "hello",
    body: str = "plain body",
) -> bytes:
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = to
    msg["Subject"] = subject
    msg["Message-ID"] = f"<{uuid4().hex}@remote.example>"
    msg.set_content(body)
    return msg.as_bytes()


def _invite_mime() -> bytes:
    """An inbound iMIP REQUEST (the test_eas_meeting_response.py fixture shape)."""
    organizer = Party(email=SENDER, name="Carol")
    alice = Party(email=OWNER, name="Alice")
    vcalendar = build_vcalendar(
        uid="rules-uid-1",
        dtstamp="20260709T120000Z",
        dtstart="20260720T160000Z",
        dtend="20260720T170000Z",
        summary="Design review",
        organizer=organizer,
        attendees=[alice],
        location="Zoom",
        sequence=0,
        method="REQUEST",
    )
    return build_meeting_email(
        organizer=organizer,
        attendees=[alice],
        subject="Design review",
        vcalendar=vcalendar,
        method="REQUEST",
    )


def test_rule_move_action(factory: sessionmaker[Session]) -> None:
    """A matching move rule files the delivered item; a non-matching rule is inert."""
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        inbox = _inbox(session, mailbox)
        filed = create_folder(
            session, mailbox_id=mailbox.id, parent_fid=inbox.fid, display_name="Filed"
        )
        _add_rule(session, mailbox, predicate="subject:invoice", actions=[{"move": filed.fid}])
        # Predicate discrimination: a non-matching rule must NOT fire (a delete
        # here would be loudly visible).
        _add_rule(
            session,
            mailbox,
            predicate="subject:zzz-no-match",
            actions=[{"delete": True}],
            priority=9,
        )

        item = deliver(session, mailbox, _mail(subject="Your invoice is ready"))

        assert item.folder_id == filed.id
        assert session.scalars(select(Item).where(Item.folder_id == inbox.id)).all() == []
        # the move tombstoned the Inbox copy at the same watermark position
        tombs = session.scalars(
            select(ItemTombstone).where(ItemTombstone.mailbox_id == mailbox.id)
        ).all()
        assert [t.folder_fid for t in tombs] == [inbox.fid]


def test_rule_copy_action(factory: sessionmaker[Session]) -> None:
    """A copy rule leaves the original in the Inbox and adds a fresh copy."""
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        inbox = _inbox(session, mailbox)
        copies = create_folder(
            session, mailbox_id=mailbox.id, parent_fid=inbox.fid, display_name="Copies"
        )
        _add_rule(session, mailbox, predicate="from:carol", actions=[{"copy": copies.fid}])

        item = deliver(session, mailbox, _mail(sender=SENDER, subject="carbon me"))

        assert item.folder_id == inbox.id  # original untouched, no tombstone
        assert session.scalars(select(ItemTombstone)).all() == []
        (copy,) = session.scalars(select(Item).where(Item.folder_id == copies.id)).all()
        assert copy.subject == item.subject
        assert copy.mid != item.mid


def test_rule_mark_read_action(factory: sessionmaker[Session]) -> None:
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        _add_rule(session, mailbox, predicate="body:budget", actions=[{"markRead": True}])

        item = deliver(session, mailbox, _mail(body="The budget numbers are attached"))

        assert item.is_read is True


def test_rule_categorize_action(factory: sessionmaker[Session]) -> None:
    """Categorize stamps the store-level CATEGORIES_KEY row."""
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        _add_rule(session, mailbox, predicate="to:alice", actions=[{"categorize": ["Red", "Blue"]}])

        item = deliver(session, mailbox, _mail(to=OWNER))

        (row,) = _category_rows(session, item.id)
        assert json.loads(row.value_text or "") == ["Red", "Blue"]


def test_rule_delete_action(factory: sessionmaker[Session]) -> None:
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        inbox = _inbox(session, mailbox)
        _add_rule(session, mailbox, predicate="subject:spam", actions=[{"delete": True}])

        deliver(session, mailbox, _mail(subject="spam offer"))

        # Delete is the move to Deleted Items it is in Exchange (delivery-rules-2), not a purge
        (item,) = session.scalars(select(Item)).all()
        deleted = folder_by_role(session, mailbox.id, SpecialFolder.DELETED)
        assert deleted is not None and item.folder_id == deleted.id
        (tomb,) = session.scalars(select(ItemTombstone)).all()
        assert tomb.folder_fid == inbox.fid


def test_rule_priority_ordering(factory: sessionmaker[Session]) -> None:
    """Lower priority evaluates first; the later rule's categorize wins.

    The priority-5 rule is seeded FIRST (lower id), so a buggy id-ordered scan
    would run it first and finish on ["Earlier"] — the assert discriminates.
    """
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        _add_rule(session, mailbox, actions=[{"categorize": ["Later"]}], priority=5, name="later")
        _add_rule(
            session, mailbox, actions=[{"categorize": ["Earlier"]}], priority=1, name="earlier"
        )

        item = deliver(session, mailbox, _mail())

        (row,) = _category_rows(session, item.id)
        assert json.loads(row.value_text or "") == ["Later"]


def test_stop_processing_rules_halts_later_rules(factory: sessionmaker[Session]) -> None:
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        _add_rule(
            session,
            mailbox,
            actions=[{"categorize": ["First"]}, {"stop": True}],
            priority=1,
            stop=True,
        )
        _add_rule(session, mailbox, actions=[{"markRead": True}], priority=2)

        item = deliver(session, mailbox, _mail())

        (row,) = _category_rows(session, item.id)
        assert json.loads(row.value_text or "") == ["First"]  # the stop rule ran
        assert item.is_read is False  # the later rule never did


def test_rule_skips_meeting_class(factory: sessionmaker[Session]) -> None:
    """The ordering fence: even a match-all rule never fires on a meeting class."""
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        inbox = _inbox(session, mailbox)
        filed = create_folder(
            session, mailbox_id=mailbox.id, parent_fid=inbox.fid, display_name="Filed"
        )
        _add_rule(session, mailbox, actions=[{"move": filed.fid}])

        item = deliver(session, mailbox, _invite_mime())

        assert item.message_class == "IPM.Schedule.Meeting.Request"
        assert item.folder_id == inbox.id  # the rule did NOT move it


def test_rule_not_run_when_hooks_false(factory: sessionmaker[Session]) -> None:
    """Loop safety: a secondary (hooks=False) delivery runs no rule."""
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        inbox = _inbox(session, mailbox)
        filed = create_folder(
            session, mailbox_id=mailbox.id, parent_fid=inbox.fid, display_name="Filed"
        )
        _add_rule(session, mailbox, actions=[{"move": filed.fid}])

        item = deliver(session, mailbox, _mail(), hooks=False)

        assert item.folder_id == inbox.id


@pytest.mark.parametrize("mark_read_first", [False, True])
def test_mark_read_before_move_single_add(
    factory: sessionmaker[Session], mark_read_first: bool
) -> None:
    """The pinned MarkAsRead-before-Move reorder, in EITHER stored order.

    With mark-read applied first, move_item's stamp is the LAST change number
    (``added_to_folder_cn == change_number``), so the destination's delta scan
    reads exactly one Add — never Add+Change. A stored-order executor would
    leave ``change_number > added_to_folder_cn`` in the move-then-markRead
    parametrization.
    """
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        inbox = _inbox(session, mailbox)
        filed = create_folder(
            session, mailbox_id=mailbox.id, parent_fid=inbox.fid, display_name="Filed"
        )
        move: dict[str, object] = {"move": filed.fid}
        mark: dict[str, object] = {"markRead": True}
        _add_rule(session, mailbox, actions=[mark, move] if mark_read_first else [move, mark])
        watermark = current_watermark(session, mailbox.id)

        item = deliver(session, mailbox, _mail())

        assert item.is_read is True
        assert item.folder_id == filed.id
        assert item.added_to_folder_cn == item.change_number
        result = sync_folder_items(session, filed, watermark)
        assert [(d.kind, d.mid) for d in result.item_changes] == [(ChangeKind.ADD, item.mid)]


def test_oof_dup_does_not_roll_back_rule_move(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Independent savepoints: an OOF uq_oof_reply_log IntegrityError inside the
    OOF/fan-out savepoint does NOT roll back the committed rule move."""
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        inbox = _inbox(session, mailbox)
        filed = create_folder(
            session, mailbox_id=mailbox.id, parent_fid=inbox.fid, display_name="Filed"
        )
        _add_rule(session, mailbox, actions=[{"move": filed.fid}])
        owner_id = mailbox.owner_user_id
        session.add(OofReplyLog(user_id=owner_id, activation_id=1, sender=SENDER))
        session.flush()

        def dup_reply(session_: Session, *_args: object) -> list[tuple[int, int]]:
            # The belt-and-braces concurrent-duplicate path: a second row for
            # the same (user, activation, sender) violates uq_oof_reply_log at
            # flush, raising IntegrityError inside the OOF savepoint.
            session_.add(OofReplyLog(user_id=owner_id, activation_id=1, sender=SENDER))
            session_.flush()
            raise AssertionError("unreachable — the duplicate flush must raise")

        monkeypatch.setattr("pyexchangeserver.oof.maybe_oof_reply", dup_reply)

        item = deliver(session, mailbox, _mail(sender=SENDER))

        assert item.folder_id == filed.id  # the committed rule move survived
        # ... while the OOF savepoint's duplicate row rolled back alone
        assert len(session.scalars(select(OofReplyLog)).all()) == 1


def test_rule_failure_does_not_roll_back_oof_reply(factory: sessionmaker[Session]) -> None:
    """Independent savepoints, other direction: a failing rule action (a Move to
    a since-deleted folder) rolls back ONLY the rules savepoint; the committed
    OOF reply and its OofReplyLog dedup row survive."""
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        inbox = _inbox(session, mailbox)
        session.add(
            OofSettings(
                user_id=mailbox.owner_user_id,
                state=OofState.ENABLED,
                internal_reply="Away (internal).",
                external_reply="Away (external).",
                internal_enabled=True,
                internal_body_type="TEXT",
                external_body_type="TEXT",
                external_audience="all",
                activation_id=1,
            )
        )
        session.flush()
        _add_rule(session, mailbox, actions=[{"move": 999_999}])  # unresolvable target

        item = deliver(session, mailbox, _mail(sender=SENDER))

        assert item.folder_id == inbox.id  # the failed rule left the item in place
        assert len(session.scalars(select(OutboundMessage)).all()) == 1  # reply queued
        assert len(session.scalars(select(OofReplyLog)).all()) == 1  # dedup row intact


# --------------------------------------------------------------------------- #
# The audit fix, layer 2 — fail-closed engine guard for STORED rows
#
# Layer 1 (ews/operations/updateinboxrules.py) stops NEW bad rows from being
# written. These tests cover rows that predate that guard, or were written
# directly into the store bypassing UpdateInboxRules entirely (exactly what
# each test below does) — compile_rule_predicate must fail CLOSED
# (never-match) for such a row, not fail OPEN (match-all), even though the
# stored ``predicate`` string alone is empty/insufficient to tell the two
# cases apart without also consulting the verbatim conditions_xml/
# exceptions_xml blobs.
# --------------------------------------------------------------------------- #


def test_rule_stored_row_with_unlowered_conditions_does_not_match_all(
    factory: sessionmaker[Session],
) -> None:
    """A rule row whose ``conditions_xml`` has children (t:Importance +
    t:ContainsSenderStrings — both unsupported) but whose ``predicate``
    lowered to ``""`` must NOT fire on an arbitrary delivered message.

    This row is written directly into the store, bypassing UpdateInboxRules
    entirely — modeling both "written before the write-path guard existed"
    and "written by some other path that skips it". FAILS WITHOUT THE FIX:
    pre-fix, ``compile_rule_predicate`` reads only the empty ``predicate``
    and returns match-all, so the Delete action fires on this unrelated
    message and the item is gone (a tombstone exists) instead of surviving.
    """
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        inbox = _inbox(session, mailbox)
        session.add(
            InboxRule(
                mailbox_id=mailbox.id,
                rule_id=uuid4().hex,
                display_name="unlowered",
                conditions_json=json.dumps(
                    {
                        "predicate": "",
                        "conditions_xml": (
                            "<t:Conditions><t:Importance>High</t:Importance>"
                            "<t:ContainsSenderStrings><t:String>boss</t:String>"
                            "</t:ContainsSenderStrings></t:Conditions>"
                        ),
                        "exceptions_xml": "",
                    }
                ),
                actions_json=json.dumps([{"delete": True}]),
            )
        )
        session.flush()

        item = deliver(session, mailbox, _mail())  # a message unrelated to "boss"/importance

        assert item.folder_id == inbox.id  # NOT deleted — the item survives
        assert session.scalars(select(ItemTombstone)).all() == []


def test_rule_stored_row_with_unevaluated_exceptions_does_not_fire(
    factory: sessionmaker[Session],
) -> None:
    """The t:Exceptions half of the same guard: a rule row with a REAL,
    matching lowered predicate but a non-empty ``exceptions_xml`` (never
    evaluated by this engine) must also fail CLOSED rather than fire on the
    matching predicate alone — "delete everything EXCEPT from my boss" must
    not degrade into "delete everything" just because the predicate itself
    matched. Also written directly into the store, bypassing
    UpdateInboxRules."""
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        inbox = _inbox(session, mailbox)
        session.add(
            InboxRule(
                mailbox_id=mailbox.id,
                rule_id=uuid4().hex,
                display_name="unevaluated-exceptions",
                conditions_json=json.dumps(
                    {
                        "predicate": "subject:hello",
                        "conditions_xml": (
                            "<t:Conditions><t:ContainsSubjectStrings>"
                            "<t:String>hello</t:String></t:ContainsSubjectStrings>"
                            "</t:Conditions>"
                        ),
                        "exceptions_xml": (
                            "<t:Exceptions><t:FromAddresses><t:Address>"
                            "<t:EmailAddress>boss@example.com</t:EmailAddress>"
                            "</t:Address></t:FromAddresses></t:Exceptions>"
                        ),
                    }
                ),
                actions_json=json.dumps([{"delete": True}]),
            )
        )
        session.flush()

        item = deliver(session, mailbox, _mail(subject="hello"))  # matches the predicate alone

        assert item.folder_id == inbox.id  # NOT deleted — the item survives
        assert session.scalars(select(ItemTombstone)).all() == []


# --------------------------------------------------------------------------- #
# Forward / forwardAsAttachment execution (loop-safe resend from owner)
# --------------------------------------------------------------------------- #

TARGET = "bob@example.com"  # a local mailbox — the no-cascade guard's target
EXTERNAL_TARGET = "dana@remote.example"  # a remote address — lands in envelope_to


def _mailbox_for(session: Session, address: str) -> Mailbox:
    return session.execute(
        select(Mailbox).where(Mailbox.owner.has(primary_address=address))
    ).scalar_one()


def _mail_with_attachment(
    *, sender: str = SENDER, to: str = OWNER, subject: str = "hello", body: str = "plain body"
) -> bytes:
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = to
    msg["Subject"] = subject
    msg["Message-ID"] = f"<{uuid4().hex}@remote.example>"
    msg.set_content(body)
    msg.add_attachment(
        b"file-bytes", maintype="application", subtype="octet-stream", filename="report.bin"
    )
    return msg.as_bytes()


def test_rule_forward_action_queues_outbound_from_owner(factory: sessionmaker[Session]) -> None:
    """A forward rule submits FROM the mailbox owner; an external target lands
    in the OutboundMessage envelope, stamped Auto-Submitted for loop safety."""
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        _add_rule(session, mailbox, actions=[{"forward": [EXTERNAL_TARGET]}])

        item = deliver(session, mailbox, _mail(subject="Quarterly numbers"))
        settle_rule_sends(session, factory)

        assert item.folder_id == _inbox(session, mailbox).id  # forward doesn't move the original
        (outbound,) = session.scalars(select(OutboundMessage)).all()
        assert outbound.envelope_from == OWNER
        assert json.loads(outbound.envelope_to) == [EXTERNAL_TARGET]
        sent = message_from_bytes(outbound.mime_blob)
        assert sent["From"] == OWNER
        assert sent["Subject"] == "FW: Quarterly numbers"
        assert sent["Auto-Submitted"] == "auto-forwarded"


def test_rule_forward_as_attachment_embeds_original_as_message_rfc822(
    factory: sessionmaker[Session],
) -> None:
    """forwardAsAttachment nests the ORIGINAL as one message/rfc822 part, with
    the nested message's own headers/body intact (not base64-mangled)."""
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        _add_rule(session, mailbox, actions=[{"forwardAsAttachment": [EXTERNAL_TARGET]}])

        deliver(session, mailbox, _mail(subject="Original subject", body="original body"))
        settle_rule_sends(session, factory)

        (outbound,) = session.scalars(select(OutboundMessage)).all()
        sent = message_from_bytes(outbound.mime_blob)
        rfc822_parts = [part for part in sent.walk() if part.get_content_type() == "message/rfc822"]
        assert len(rfc822_parts) == 1
        payload = rfc822_parts[0].get_payload()
        assert isinstance(payload, list) and len(payload) == 1
        nested = payload[0]
        assert isinstance(nested, Message)
        assert nested["Subject"] == "Original subject"
        assert nested["From"] == SENDER
        # submit() re-serializes with the SMTP policy (CRLF), module docstring.
        assert nested.get_payload(decode=True) == b"original body\r\n"


def test_rule_forward_inline_preserves_original_attachments(
    factory: sessionmaker[Session],
) -> None:
    """An inline forward re-attaches the original's stored attachments."""
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        _add_rule(session, mailbox, actions=[{"forward": [TARGET]}])

        deliver(session, mailbox, _mail_with_attachment(subject="With attachment"))
        settle_rule_sends(session, factory)

        bob = _mailbox_for(session, TARGET)
        bob_inbox = folder_by_role(session, bob.id, SpecialFolder.INBOX)
        assert bob_inbox is not None
        (forwarded,) = session.scalars(select(Item).where(Item.folder_id == bob_inbox.id)).all()
        assert forwarded.subject == "FW: With attachment"
        assert [a.name for a in forwarded.attachments] == ["report.bin"]
        assert forwarded.attachments[0].content == b"file-bytes"


def _mail_html(
    *, sender: str = SENDER, to: str = OWNER, subject: str = "hello", html_body: str = "<p>hi</p>"
) -> bytes:
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = to
    msg["Subject"] = subject
    msg["Message-ID"] = f"<{uuid4().hex}@remote.example>"
    msg.set_content(html_body, subtype="html")
    return msg.as_bytes()


def test_rule_forward_inline_html_original_sent_as_html_part(
    factory: sessionmaker[Session],
) -> None:
    """An HTML-bodied original forwards as a ``text/html`` part carrying the
    ORIGINAL markup rendered — not the HTML source dumped as ``text/plain``
    (finding #11: ``set_content(body)`` with no subtype defaults to plain,
    so a recipient's MUA used to show the literal ``<b>`` tags instead of
    bold text)."""
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        _add_rule(session, mailbox, actions=[{"forward": [EXTERNAL_TARGET]}])

        deliver(
            session,
            mailbox,
            _mail_html(subject="Styled update", html_body="<p>Hi <b>there</b></p>"),
        )
        settle_rule_sends(session, factory)

        (outbound,) = session.scalars(select(OutboundMessage)).all()
        sent = message_from_bytes(outbound.mime_blob)
        assert sent.get_content_type() == "text/html"
        content = sent.get_payload(decode=True)
        assert isinstance(content, bytes)
        assert b"<b>there</b>" in content


def test_rule_forward_inline_plain_original_stays_plain(factory: sessionmaker[Session]) -> None:
    """A plain-text original still forwards as ``text/plain`` — the HTML
    branch added for #11 must not regress the existing plain-body path."""
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        _add_rule(session, mailbox, actions=[{"forward": [EXTERNAL_TARGET]}])

        deliver(session, mailbox, _mail(subject="Plain update", body="just text"))
        settle_rule_sends(session, factory)

        (outbound,) = session.scalars(select(OutboundMessage)).all()
        sent = message_from_bytes(outbound.mime_blob)
        assert sent.get_content_type() == "text/plain"
        content = sent.get_payload(decode=True)
        assert isinstance(content, bytes)
        assert b"just text" in content


def test_rule_forward_local_target_delivers_without_cascading_rules(
    factory: sessionmaker[Session],
) -> None:
    """Loop safety: the forward's local delivery runs with hooks off, so the
    target mailbox's OWN forward rule never fires — no cascade."""
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        bob = _mailbox_for(session, TARGET)
        _add_rule(session, mailbox, actions=[{"forward": [TARGET]}])
        _add_rule(session, bob, actions=[{"forward": [EXTERNAL_TARGET]}])

        deliver(session, mailbox, _mail())
        settle_rule_sends(session, factory)

        bob_inbox = folder_by_role(session, bob.id, SpecialFolder.INBOX)
        assert bob_inbox is not None
        assert len(session.scalars(select(Item).where(Item.folder_id == bob_inbox.id)).all()) == 1
        # Only alice's own forward submit() call created an OutboundMessage row
        # (a local target has an empty envelope_to); bob's rule never ran, so
        # nothing was ever queued for EXTERNAL_TARGET.
        (outbound,) = session.scalars(select(OutboundMessage)).all()
        assert json.loads(outbound.envelope_to) == []


def test_rule_forward_skips_self_target(factory: sessionmaker[Session]) -> None:
    """A forward target that resolves to the mailbox OWNER is a self-loop —
    dropped, and an all-dropped recipient set forwards nothing at all."""
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        _add_rule(session, mailbox, actions=[{"forward": [OWNER]}])

        deliver(session, mailbox, _mail())

        assert session.scalars(select(OutboundMessage)).all() == []


def test_rule_forward_skips_reflect_back_to_sender(factory: sessionmaker[Session]) -> None:
    """A forward target that IS the original message's sender reflects the
    message straight back — dropped, same as the self-loop guard."""
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        _add_rule(session, mailbox, actions=[{"forward": [SENDER]}])

        deliver(session, mailbox, _mail(sender=SENDER))

        assert session.scalars(select(OutboundMessage)).all() == []


def test_rule_forward_skips_auto_submitted_message(factory: sessionmaker[Session]) -> None:
    """A delivered message already marked Auto-Submitted is never forwarded —
    breaks an auto-forward <-> auto-reply/auto-forward loop."""
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        _add_rule(session, mailbox, actions=[{"forward": [EXTERNAL_TARGET]}])

        msg = EmailMessage()
        msg["From"] = SENDER
        msg["To"] = OWNER
        msg["Subject"] = "auto"
        msg["Auto-Submitted"] = "auto-generated"
        msg.set_content("body")

        deliver(session, mailbox, msg.as_bytes())

        assert session.scalars(select(OutboundMessage)).all() == []


def _dsn_bounce_mime() -> bytes:
    """An [RFC 3464] delivery-status notification with NEITHER Auto-Submitted
    NOR a null Return-Path stamped — the exact shape that used to sail
    through both :func:`~pyexchangeserver.rules.engine._is_auto_generated`
    guards (finding #7: nothing on the final-delivery path stamps
    Return-Path, so this is not a hypothetical) and get forwarded, only to
    bounce again and be re-forwarded — an unbounded loop."""
    return (
        b"From: mailer-daemon@mx.example\r\n"
        b"To: alice@example.com\r\n"
        b"Subject: Undelivered Mail Returned to Sender\r\n"
        b"Content-Type: multipart/report; report-type=delivery-status;\r\n"
        b' boundary="RPT-BOUNDARY"\r\n'
        b"\r\n"
        b"--RPT-BOUNDARY\r\n"
        b"Content-Type: text/plain\r\n\r\n"
        b"Your message could not be delivered.\r\n"
        b"--RPT-BOUNDARY\r\n"
        b"Content-Type: text/plain\r\n\r\n"
        b"Diagnostic-Code: smtp; 550 user unknown\r\n"
        b"--RPT-BOUNDARY--\r\n"
    )


def test_rule_forward_skips_dsn_bounce_without_auto_submitted(
    factory: sessionmaker[Session],
) -> None:
    """A DSN/bounce lacking BOTH Auto-Submitted and a null Return-Path is
    still never forwarded — the added ``multipart/report;
    report-type=delivery-status`` guard closes the mail-loop gap the
    Return-Path check alone left open (finding #7)."""
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        _add_rule(session, mailbox, actions=[{"forward": [EXTERNAL_TARGET]}])

        deliver(session, mailbox, _dsn_bounce_mime())

        assert session.scalars(select(OutboundMessage)).all() == []


def test_rule_forward_skips_dsn_without_auto_submitted_header(
    factory: sessionmaker[Session],
) -> None:
    """The bounce-loop defect this fixes: an [RFC 3464] delivery-status
    notification (``multipart/report; report-type=delivery-status``) must
    never be forwarded — EVEN when it carries no ``Auto-Submitted`` header at
    all. [RFC 3464] §2.1 only SHOULD-recommends a DSN stamp that header (not
    a MUST), and real-world MTAs routinely omit it; before this fix the
    ``Auto-Submitted`` check was the ONLY guard, so a bounce shaped exactly
    like this one sailed straight through and got forwarded — our own
    forward's bounce, forwarded again, an unbounded bounce<->forward loop.
    :func:`~pyexchangeserver.rules.engine._is_auto_generated` now also
    recognises a DSN structurally (any ``multipart/report``), the same way
    :mod:`pyexchangeserver.smtp.dsn` already does for its own
    bounce-of-a-bounce suppression."""
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        _add_rule(session, mailbox, actions=[{"forward": [EXTERNAL_TARGET]}])

        dsn = (
            b"From: Mail Delivery System <MAILER-DAEMON@remote.example>\r\n"
            b"To: alice@example.com\r\n"
            b"Subject: Undelivered Mail Returned to Sender\r\n"
            b"Message-ID: <ndr-1@remote.example>\r\n"
            b'Content-Type: multipart/report; report-type=delivery-status; boundary="b"\r\n'
            b"\r\n"
            b"--b\r\n"
            b"Content-Type: text/plain\r\n"
            b"\r\n"
            b"delivery failed\r\n"
            b"--b--\r\n"
        )

        deliver(session, mailbox, dsn)

        assert session.scalars(select(OutboundMessage)).all() == []


def test_rule_forward_ordinary_message_still_forwards(factory: sessionmaker[Session]) -> None:
    """Regression fence for the DSN guard above: a plain, non-report,
    non-auto-submitted message is unaffected and still forwards."""
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        _add_rule(session, mailbox, actions=[{"forward": [EXTERNAL_TARGET]}])

        deliver(session, mailbox, _mail())
        settle_rule_sends(session, factory)

        (outbound,) = session.scalars(select(OutboundMessage)).all()
        assert json.loads(outbound.envelope_to) == [EXTERNAL_TARGET]


def test_rule_redirect_skips_dsn_without_auto_submitted_header(
    factory: sessionmaker[Session],
) -> None:
    """Same DSN guard, same loop, on the OTHER action that shares
    :func:`~pyexchangeserver.rules.engine._is_auto_generated`
    (:func:`~pyexchangeserver.rules.engine._redirect_item`)."""
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        _add_rule(session, mailbox, actions=[{"redirect": [EXTERNAL_TARGET]}])

        dsn = (
            b"From: Mail Delivery System <MAILER-DAEMON@remote.example>\r\n"
            b"To: alice@example.com\r\n"
            b"Subject: Undelivered Mail Returned to Sender\r\n"
            b"Message-ID: <ndr-2@remote.example>\r\n"
            b'Content-Type: multipart/report; report-type=delivery-status; boundary="b"\r\n'
            b"\r\n"
            b"--b\r\n"
            b"Content-Type: text/plain\r\n"
            b"\r\n"
            b"delivery failed\r\n"
            b"--b--\r\n"
        )

        deliver(session, mailbox, dsn, config=_srs_config())

        assert session.scalars(select(OutboundMessage)).all() == []


def test_rule_delete_action_still_forwards(factory: sessionmaker[Session]) -> None:
    """ "Forward it and delete it" does both: the item goes to Deleted Items and the forward is
    sent (delivery-rules-2: Delete used to purge the item and drop the forward)."""
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        _add_rule(session, mailbox, actions=[{"forward": [EXTERNAL_TARGET]}, {"delete": True}])

        item = deliver(session, mailbox, _mail())
        settle_rule_sends(session, factory)

        deleted = folder_by_role(session, mailbox.id, SpecialFolder.DELETED)
        assert deleted is not None and item.folder_id == deleted.id
        (outbound,) = session.scalars(select(OutboundMessage)).all()
        assert json.loads(outbound.envelope_to) == [EXTERNAL_TARGET]


# --------------------------------------------------------------------------- #
# RedirectToRecipients execution (SRS)
# --------------------------------------------------------------------------- #

SRS_SECRET = "test-srs-secret"  # noqa: S105 - test fixture value, not a real credential
SRS_DOMAIN = "example.com"


def _srs_config() -> Config:
    return Config(srs_secret=SRS_SECRET, srs_domain=SRS_DOMAIN)


@pytest.mark.parametrize("action", ["forward", "forwardAsAttachment", "redirect"])
def test_a_long_line_goes_on_short_unless_the_message_goes_on_as_it_came(
    factory: sessionmaker[Session], action: str
) -> None:
    """A page of HTML in one line arrives as it was written. What the server composes from it has
    lines of its own; the original itself, sent on or attached whole, stays what it was (a new
    line end would break its sender's DKIM signature)."""
    page = "<p>" + "offer of the day " * 400 + "</p>"
    raw = (
        f"From: {SENDER}\r\nTo: {OWNER}\r\nSubject: Winter\r\nMessage-ID: <w@remote.example>\r\n"
        f"MIME-Version: 1.0\r\nContent-Type: text/html; charset=us-ascii\r\n\r\n{page}\r\n"
    ).encode()
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        _add_rule(session, mailbox, actions=[{action: [EXTERNAL_TARGET]}])
        deliver(session, mailbox, raw, config=_srs_config())
        settle_rule_sends(session, factory, config=_srs_config())
        (outbound,) = session.scalars(select(OutboundMessage)).all()
        sent = bytes(outbound.mime_blob)
    longest = max(len(line) for line in sent.split(b"\r\n"))
    if action == "forward":
        assert longest <= 998
        body = message_from_bytes(sent).get_payload(decode=True)
        assert isinstance(body, bytes) and page.encode() in body
    else:
        assert f"\r\n{page}\r\n".encode() in sent


def test_rule_redirect_action_rewrites_envelope_from_via_srs(
    factory: sessionmaker[Session],
) -> None:
    """A redirect rule, delivered with a config carrying SRS, submits the
    ORIGINAL message verbatim (From unchanged) with the envelope MAIL FROM
    rewritten to an SRS0 address at ``srs_domain`` that decodes back to the
    original sender — so a downstream bounce comes back here, SPF-aligned."""
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        _add_rule(session, mailbox, actions=[{"redirect": [EXTERNAL_TARGET]}])

        item = deliver(session, mailbox, _mail(subject="Quarterly numbers"), config=_srs_config())
        settle_rule_sends(session, factory, config=_srs_config())

        assert item.folder_id == _inbox(session, mailbox).id  # redirect doesn't move the original
        (outbound,) = session.scalars(select(OutboundMessage)).all()
        assert json.loads(outbound.envelope_to) == [EXTERNAL_TARGET]
        assert outbound.envelope_from != SENDER  # rewritten, not the raw original sender
        local_part, _, domain = outbound.envelope_from.partition("@")
        assert domain == SRS_DOMAIN
        assert is_srs(local_part)
        assert srs_reverse(local_part, SRS_SECRET) == SENDER

        sent = message_from_bytes(outbound.mime_blob)
        assert sent["From"] == SENDER  # PRESERVED — unlike forward, not rewritten to the owner
        assert sent["Subject"] == "Quarterly numbers"  # no "FW:" prefix — verbatim resend
        assert sent["Auto-Submitted"] == "auto-forwarded"


def _dkim_signed_mime(*, subject: str) -> tuple[bytes, bytes]:
    """A message carrying a long, realistically-folded DKIM-Signature header
    over an RFC 2047-encoded Subject, plus the exact bytes of that header so
    the caller can assert on byte-identity. The ``b=`` value is folded every
    70 columns — the shape a real DKIM signer produces (RFC 6376 folding
    inserted independently of word boundaries) — which is also the shape
    finding #10's parse-then-``as_bytes()`` round-trip corrupts: Python's
    header folder cannot re-fold a token this long without either changing
    the header's actual text or forcing it through RFC 2047 encoding."""
    blob = "".join(str(i % 10) for i in range(300))
    folded_b = "\r\n ".join(textwrap.wrap(blob, 70))
    dkim_header = (
        b"DKIM-Signature: v=1; a=rsa-sha256; c=relaxed/relaxed; d=remote.example;\r\n"
        b" s=sel; h=from:to:subject; bh=abc123abc123abc123abc123abc123abc123==;\r\n"
        b" b=" + folded_b.encode() + b"\r\n"
    )
    raw = (
        b"From: " + SENDER.encode() + b"\r\n"
        b"To: " + OWNER.encode() + b"\r\n"
        b"Subject: =?UTF-8?Q?Quarterly_Report_=E2=98=83?=\r\n"
        + dkim_header
        + b"Message-ID: <"
        + uuid4().hex.encode()
        + b"@remote.example>\r\n"
        b"Date: Fri, 07 Aug 2026 12:00:00 +0000\r\n"
        b"\r\n"
        b"body text\r\n"
    )
    return raw, dkim_header


def test_rule_redirect_preserves_dkim_signature_bytes_verbatim(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The redirect's composition must hand the send's preparation the message bytes UNCHANGED
    (finding #10) so a long/RFC-2047-signed-header original DKIM signature
    survives: the old ``message_from_bytes(raw_original, policy=_default_policy)
    .as_bytes()`` round-trip refolds every header from scratch and corrupts a
    long whitespace-free ``b=`` token (or an RFC 2047-encoded header) even
    though only ``Auto-Submitted`` was meant to change.

    Spies on ``prepare_submission`` (the wrapper-around-the-real-thing pattern of
    ``test_redirect_item_helper_receives_config_and_arc_seal_kwargs`` in
    test_arc_sealing.py) to capture the exact bytes the redirect itself composed, which is the
    scope of this fix, rather than asserting on ``OutboundMessage.mime_blob``:
    the preparation's OWN ``_prepare_for_transmission`` step (smtp/submission.py, outside this
    group's edit scope) applies to EVERY submission regardless of this fix, so it is not a
    reliable signal of whether the redirect still performs its OWN now-removed lossy round-trip.
    (The redirect is composed after the delivery commits, by
    ``pendingsend``, which calls ``prepare_submission``; it used to be composed by the engine, which
    called ``submit``.)
    """
    calls: list[bytes] = []
    real_prepare = prepare_submission

    def _capturing_prepare(raw: bytes, **kwargs: object) -> object:
        calls.append(raw)
        return real_prepare(raw, **kwargs)  # ty: ignore[invalid-argument-type]

    monkeypatch.setattr("pyexchangeserver.pendingsend.prepare_submission", _capturing_prepare)

    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        _add_rule(session, mailbox, actions=[{"redirect": [EXTERNAL_TARGET]}])
        raw, dkim_header = _dkim_signed_mime(subject="Quarterly Report")

        deliver(session, mailbox, raw, config=_srs_config())
        settle_rule_sends(session, factory, config=_srs_config())

    assert len(calls) == 1
    assert dkim_header in calls[0]
    assert b"Subject: =?UTF-8?Q?Quarterly_Report_=E2=98=83?=" in calls[0]


def test_rule_redirect_without_config_does_not_fire(factory: sessionmaker[Session]) -> None:
    """A redirect rule delivered WITHOUT a config (the default, e.g. every
    non-inbound-SMTP ``deliver()`` caller in this cut) never fires — there is
    no SRS to rewrite the envelope with, so it is skipped rather than sent
    with an unrewritten (misaligned) envelope sender."""
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        _add_rule(session, mailbox, actions=[{"redirect": [EXTERNAL_TARGET]}])

        deliver(session, mailbox, _mail())  # config defaults to None

        assert session.scalars(select(OutboundMessage)).all() == []


def test_rule_redirect_with_config_missing_srs_fields_does_not_fire(
    factory: sessionmaker[Session],
) -> None:
    """A config-carrying delivery with SRS unset (``Config()`` defaults) is
    the same "SRS off" case as no config at all — the defensive guard inside
    :func:`pyexchangeserver.rules.engine._redirect_item`, independent of the
    write-path admission gate."""
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        _add_rule(session, mailbox, actions=[{"redirect": [EXTERNAL_TARGET]}])

        deliver(session, mailbox, _mail(), config=Config())

        assert session.scalars(select(OutboundMessage)).all() == []


def test_rule_redirect_skips_self_and_sender_targets(factory: sessionmaker[Session]) -> None:
    """Same recipient-resolution guards as forward: a target resolving to the
    owner (self-loop) or the original sender (reflect-back) is dropped."""
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        _add_rule(session, mailbox, actions=[{"redirect": [OWNER, SENDER]}])

        deliver(session, mailbox, _mail(sender=SENDER), config=_srs_config())

        assert session.scalars(select(OutboundMessage)).all() == []


def test_rule_redirect_skips_auto_submitted_message(factory: sessionmaker[Session]) -> None:
    """A delivered message already marked Auto-Submitted is never redirected —
    same loop guard as forward."""
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        _add_rule(session, mailbox, actions=[{"redirect": [EXTERNAL_TARGET]}])

        msg = EmailMessage()
        msg["From"] = SENDER
        msg["To"] = OWNER
        msg["Subject"] = "auto"
        msg["Auto-Submitted"] = "auto-generated"
        msg.set_content("body")

        deliver(session, mailbox, msg.as_bytes(), config=_srs_config())

        assert session.scalars(select(OutboundMessage)).all() == []


def test_rule_redirect_unrewritable_originator_skips_but_preserves_sibling_action(
    factory: sessionmaker[Session], caplog: pytest.LogCaptureFixture
) -> None:
    """A stored originator :func:`~pyexchangeserver.smtp.srs.srs_forward`
    cannot rewrite at all (no ``@`` in the stored address — a malformed/
    legacy value) must skip ONLY the redirect action, logged — never let the
    resulting ``SrsMalformed`` escape :func:`~pyexchangeserver.rules.engine.
    _redirect_item`. Before the fix that exception propagated out of
    ``maybe_apply_rules`` into ``delivery.py``'s rules SAVEPOINT, which rolls
    back on ANY exception — silently undoing every action every rule already
    applied to this delivery, not just the redirect. The ``categorize``
    sibling action on the SAME matched rule must still be committed."""
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        _add_rule(
            session,
            mailbox,
            actions=[{"categorize": ["Flagged"]}, {"redirect": [EXTERNAL_TARGET]}],
        )

        with caplog.at_level(logging.WARNING, logger="pyexchangeserver.rules.engine"):
            # "postmaster" (no "@" at all) is what a malformed/legacy stored
            # From resolves to (email.utils.getaddresses treats a bare token
            # as the address) — srs_forward raises SrsMalformed on it.
            item = deliver(session, mailbox, _mail(sender="postmaster"), config=_srs_config())

        assert session.scalars(select(OutboundMessage)).all() == []  # redirect skipped
        assert "cannot be SRS-rewritten" in caplog.text

        # The sibling categorize action was NOT rolled back with the redirect.
        rows = _category_rows(session, item.id)
        assert len(rows) == 1
        assert json.loads(rows[0].value_text or "") == ["Flagged"]


def test_stamp_auto_submitted_prepends_when_absent() -> None:
    """The common case: no pre-existing ``Auto-Submitted`` header — the new
    one is simply prepended, every other byte (including the exact CRLF
    choices) untouched."""
    original = b"From: carol@remote.example\r\nSubject: hi\r\n\r\nbody\r\n"

    stamped = _stamp_auto_submitted(original)

    assert stamped == b"Auto-Submitted: auto-forwarded\r\n" + original


def test_stamp_auto_submitted_replaces_existing_header_byte_exact() -> None:
    """:func:`~pyexchangeserver.rules.engine._stamp_auto_submitted` — the
    byte-preserving transform :func:`~pyexchangeserver.rules.engine.
    _redirect_item` uses in place of a parse+``as_bytes()`` round trip — must
    REPLACE a pre-existing ``Auto-Submitted`` header rather than duplicate
    it, and must not touch a single byte outside that one header's own
    line(s): every other header, the header/body blank-line separator, and
    the entire body (including a mixed CRLF-headers/bare-LF-body original,
    as real relayed mail sometimes is) survive exactly."""
    original = (
        b"Received: from mx1 by mx2; Tue, 04 Aug 2026 12:00:00 +0000\r\n"
        b"From: carol@remote.example\r\n"
        b"Auto-Submitted: no\r\n"
        b"Subject: quarterly numbers\r\n"
        b"\r\n"
        b"body line one\n"
        b"body line two, no CR\n"
    )

    stamped = _stamp_auto_submitted(original)

    assert stamped.count(b"Auto-Submitted:") == 1  # replaced, not duplicated
    assert stamped.startswith(b"Auto-Submitted: auto-forwarded\r\n")
    # Every byte of the original OTHER than its own Auto-Submitted line
    # survives untouched, in order, bare-LF body endings included.
    without_old_header = original.replace(b"Auto-Submitted: no\r\n", b"")
    assert stamped == b"Auto-Submitted: auto-forwarded\r\n" + without_old_header


# --------------------------------------------------------------------------- #
# ServerReplyWithMessage execution (template-sourced autoresponder)
# --------------------------------------------------------------------------- #


def _seed_template(
    session: Session, mailbox: Mailbox, *, subject: str, body: str, html: bool = False
) -> Item:
    """A stored reply-TEMPLATE FAI item (is_associated) — the rule's Id target.

    FAI (associated/hidden) because a real reply template is configuration
    data, not a user-visible message, matching how the write path's ``Id``
    just names an opaque item this mailbox owns.
    """
    inbox = _inbox(session, mailbox)
    return create_item(
        session,
        folder=inbox,
        subject=subject,
        is_associated=True,
        body=body,
        native_body_type=2 if html else 1,
    )


def test_rule_replywithmessage_sends_template_reply(factory: sessionmaker[Session]) -> None:
    """A matching rule composes a NEW message From the owner To the original
    sender, sourced from the TEMPLATE's subject/body — not the delivered
    item's — stamped for loop safety."""
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        template = _seed_template(session, mailbox, subject="We got your message", body="Thanks!")
        template_id = encode_item_id(mailbox.id, template.mid)
        _add_rule(session, mailbox, actions=[{"replyWithMessage": template_id}])

        item = deliver(session, mailbox, _mail(subject="Hello", sender=SENDER))
        settle_rule_sends(session, factory)

        assert item.folder_id == _inbox(session, mailbox).id  # the delivered item is untouched
        (outbound,) = session.scalars(select(OutboundMessage)).all()
        assert outbound.envelope_from == OWNER
        assert json.loads(outbound.envelope_to) == [SENDER]
        sent = message_from_bytes(outbound.mime_blob)
        assert sent["From"] == OWNER
        assert sent["To"] == SENDER
        assert sent["Subject"] == "We got your message"  # the TEMPLATE's subject, no prefix
        assert sent.get_payload(decode=True) == b"Thanks!\r\n"  # the TEMPLATE's body
        assert sent["Auto-Submitted"] == "auto-replied"
        assert sent["X-Auto-Response-Suppress"] == "All"


def test_rule_replywithmessage_threads_in_reply_to_original(factory: sessionmaker[Session]) -> None:
    """In-Reply-To/References carry the DELIVERED item's Message-ID, threading
    the reply under the original ([RFC 5322])."""
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        template = _seed_template(session, mailbox, subject="Ack", body="Got it")
        template_id = encode_item_id(mailbox.id, template.mid)
        _add_rule(session, mailbox, actions=[{"replyWithMessage": template_id}])

        original = EmailMessage()
        original["From"] = SENDER
        original["To"] = OWNER
        original["Subject"] = "question"
        original["Message-ID"] = "<original-123@remote.example>"
        original.set_content("body")

        deliver(session, mailbox, original.as_bytes())
        settle_rule_sends(session, factory)

        (outbound,) = session.scalars(select(OutboundMessage)).all()
        sent = message_from_bytes(outbound.mime_blob)
        assert sent["In-Reply-To"] == "<original-123@remote.example>"
        assert sent["References"] == "<original-123@remote.example>"


def test_rule_replywithmessage_names_a_long_id_as_it_is(factory: sessionmaker[Session]) -> None:
    """Compared as it stands in the bytes: an id of 78 characters or more went as encoded words."""
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        template = _seed_template(session, mailbox, subject="Ack", body="Got it")
        _add_rule(
            session,
            mailbox,
            actions=[{"replyWithMessage": encode_item_id(mailbox.id, template.mid)}],
        )
        raw = f"From: {SENDER}\r\nTo: {OWNER}\r\nMessage-ID: {MICROSOFT_365_ID}\r\n\r\nhi\r\n"
        deliver(session, mailbox, raw.encode())
        settle_rule_sends(session, factory)

        (outbound,) = session.scalars(select(OutboundMessage)).all()
        assert raw_fields(outbound.mime_blob, "In-Reply-To") == [MICROSOFT_365_ID]
        assert raw_fields(outbound.mime_blob, "References") == [MICROSOFT_365_ID]


def test_rule_forward_as_attachment_keeps_the_ids_of_the_original(
    factory: sessionmaker[Session],
) -> None:
    """The original is written again inside the forward: whoever answers it from there names the
    messages it names."""
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        _add_rule(session, mailbox, actions=[{"forwardAsAttachment": [EXTERNAL_TARGET]}])
        raw = (
            f"From: {SENDER}\r\nTo: {OWNER}\r\nSubject: Offer\r\nMessage-ID: {AMAZON_SES_ID}\r\n"
            f"In-Reply-To: {MICROSOFT_365_ID}\r\nReferences: <first@remote.example>\r\n"
            f" {MICROSOFT_365_ID}\r\n\r\nhi\r\n"
        )
        deliver(session, mailbox, raw.encode())
        settle_rule_sends(session, factory)

        (outbound,) = session.scalars(select(OutboundMessage)).all()
        inside = outbound.mime_blob.partition(b"Content-Type: message/rfc822")[2]
        inside = inside.partition(b"\r\n\r\n")[2]
        assert raw_fields(inside, "Message-ID") == [AMAZON_SES_ID]
        assert raw_fields(inside, "In-Reply-To") == [MICROSOFT_365_ID]
        assert raw_fields(inside, "References") == [f"<first@remote.example> {MICROSOFT_365_ID}"]


def test_rule_replywithmessage_skips_bulk_precedence_message(
    factory: sessionmaker[Session],
) -> None:
    """Unlike forward's narrower two-guard chain, ServerReplyWithMessage
    reuses the FULL six-guard [RFC 3834] chain
    (:func:`pyexchangeserver.oof._suppresses_auto_reply`) — a Precedence: bulk
    message is suppressed here even though forward would still forward it,
    proving the full-chain reuse rather than a duplicated narrow check."""
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        template = _seed_template(session, mailbox, subject="Ack", body="Got it")
        template_id = encode_item_id(mailbox.id, template.mid)
        _add_rule(session, mailbox, actions=[{"replyWithMessage": template_id}])

        msg = EmailMessage()
        msg["From"] = SENDER
        msg["To"] = OWNER
        msg["Subject"] = "newsletter"
        msg["Precedence"] = "bulk"
        msg.set_content("body")

        deliver(session, mailbox, msg.as_bytes())

        assert session.scalars(select(OutboundMessage)).all() == []


def test_rule_replywithmessage_skips_auto_submitted_message(factory: sessionmaker[Session]) -> None:
    """A delivered message already marked Auto-Submitted draws no auto-reply —
    same guard (1) as OOF."""
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        template = _seed_template(session, mailbox, subject="Ack", body="Got it")
        template_id = encode_item_id(mailbox.id, template.mid)
        _add_rule(session, mailbox, actions=[{"replyWithMessage": template_id}])

        msg = EmailMessage()
        msg["From"] = SENDER
        msg["To"] = OWNER
        msg["Subject"] = "auto"
        msg["Auto-Submitted"] = "auto-generated"
        msg.set_content("body")

        deliver(session, mailbox, msg.as_bytes())

        assert session.scalars(select(OutboundMessage)).all() == []


def test_rule_replywithmessage_skips_self_sender(factory: sessionmaker[Session]) -> None:
    """Never reply to self: a delivered item whose From resolves to the
    mailbox owner draws no auto-reply."""
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        template = _seed_template(session, mailbox, subject="Ack", body="Got it")
        template_id = encode_item_id(mailbox.id, template.mid)
        _add_rule(session, mailbox, actions=[{"replyWithMessage": template_id}])

        deliver(session, mailbox, _mail(sender=OWNER))

        assert session.scalars(select(OutboundMessage)).all() == []


def test_rule_replywithmessage_skips_unresolvable_template(factory: sessionmaker[Session]) -> None:
    """A rule whose template Id no longer resolves (deleted/bad) is a
    defensive, logged skip — never a blank reply, and the delivery itself is
    unaffected."""
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        bogus_id = encode_item_id(mailbox.id, 999_999)  # no item with this mid
        _add_rule(session, mailbox, actions=[{"replyWithMessage": bogus_id}])

        item = deliver(session, mailbox, _mail())

        assert item.folder_id == _inbox(session, mailbox).id
        assert session.scalars(select(OutboundMessage)).all() == []


def test_rule_replywithmessage_skips_empty_template(factory: sessionmaker[Session]) -> None:
    """A template with neither subject nor body is the same defensive skip —
    a mis-authored template must never send a blank reply."""
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        template = _seed_template(session, mailbox, subject="", body="")
        template_id = encode_item_id(mailbox.id, template.mid)
        _add_rule(session, mailbox, actions=[{"replyWithMessage": template_id}])

        deliver(session, mailbox, _mail())

        assert session.scalars(select(OutboundMessage)).all() == []


def test_rule_replywithmessage_local_target_delivers_without_cascading_rules(
    factory: sessionmaker[Session],
) -> None:
    """Loop safety: ``submit()``'s local delivery runs with hooks off, so the
    target mailbox's OWN forward rule never fires — no cascade (same guard as
    forward's local-target test)."""
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        bob = _mailbox_for(session, TARGET)
        template = _seed_template(session, mailbox, subject="Thanks", body="We got it")
        template_id = encode_item_id(mailbox.id, template.mid)
        _add_rule(session, mailbox, actions=[{"replyWithMessage": template_id}])
        _add_rule(session, bob, actions=[{"forward": [EXTERNAL_TARGET]}])

        deliver(session, mailbox, _mail(sender=TARGET))
        settle_rule_sends(session, factory)

        bob_inbox = folder_by_role(session, bob.id, SpecialFolder.INBOX)
        assert bob_inbox is not None
        (reply,) = session.scalars(select(Item).where(Item.folder_id == bob_inbox.id)).all()
        assert reply.subject == "Thanks"
        # bob's own forward rule never ran — nothing queued for EXTERNAL_TARGET
        (outbound,) = session.scalars(select(OutboundMessage)).all()
        assert json.loads(outbound.envelope_to) == []


def test_rule_delete_action_still_replies_with_message(factory: sessionmaker[Session]) -> None:
    """Delete moves the item to Deleted Items; the template reply is still sent."""
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        template = _seed_template(session, mailbox, subject="Ack", body="Got it")
        template_id = encode_item_id(mailbox.id, template.mid)
        _add_rule(session, mailbox, actions=[{"replyWithMessage": template_id}, {"delete": True}])

        item = deliver(session, mailbox, _mail())
        settle_rule_sends(session, factory)

        deleted = folder_by_role(session, mailbox.id, SpecialFolder.DELETED)
        assert deleted is not None and item.folder_id == deleted.id
        assert len(session.scalars(select(OutboundMessage)).all()) == 1


def test_store_properties_no_protocol_import() -> None:
    """Import-guard: the shared property-bag writer pulls in no EAS, EWS or web module.

    Fresh interpreter, as above: this process has imported those layers already.
    """
    code = (
        "import sys\n"
        "import pyexchangeserver.store.properties  # noqa: F401\n"
        "bad = sorted(\n"
        "    m for m in sys.modules\n"
        "    if m.split('.')[:2] in (['pyexchangeserver', x] for x in ('eas', 'ews', 'web'))\n"
        ")\n"
        "sys.stdout.write(repr(bad))\n"
        "sys.exit(1 if bad else 0)\n"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, (
        f"store.properties pulled in a protocol layer: {proc.stdout} {proc.stderr}"
    )


def test_contactfields_no_protocol_import() -> None:
    """Import-guard: the shared contact field rules pull in no EAS, EWS or web module.

    Fresh interpreter, as above: this process has imported those layers already.
    """
    code = (
        "import sys\n"
        "import pyexchangeserver.contactfields  # noqa: F401\n"
        "bad = sorted(\n"
        "    m for m in sys.modules\n"
        "    if m.split('.')[:2] in (['pyexchangeserver', x] for x in ('eas', 'ews', 'web'))\n"
        ")\n"
        "sys.stdout.write(repr(bad))\n"
        "sys.exit(1 if bad else 0)\n"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, (
        f"contactfields pulled in a protocol layer: {proc.stdout} {proc.stderr}"
    )


def test_taskstate_no_protocol_import() -> None:
    """Import-guard: the shared task-completion module pulls in no EAS, EWS or web module.

    Fresh interpreter, as above: this process has imported those layers already.
    """
    code = (
        "import sys\n"
        "import pyexchangeserver.taskstate  # noqa: F401\n"
        "bad = sorted(\n"
        "    m for m in sys.modules\n"
        "    if m.split('.')[:2] in (['pyexchangeserver', x] for x in ('eas', 'ews', 'web'))\n"
        ")\n"
        "sys.stdout.write(repr(bad))\n"
        "sys.exit(1 if bad else 0)\n"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, (
        f"taskstate pulled in a protocol layer: {proc.stdout} {proc.stderr}"
    )


def test_itemactions_no_protocol_import() -> None:
    """Import-guard: the shared message-action module pulls in no EAS, EWS or web module.

    Fresh interpreter, as above: this process has imported those layers already.
    """
    code = (
        "import sys\n"
        "import pyexchangeserver.itemactions  # noqa: F401\n"
        "bad = sorted(\n"
        "    m for m in sys.modules\n"
        "    if m.split('.')[:2] in (['pyexchangeserver', x] for x in ('eas', 'ews', 'web'))\n"
        ")\n"
        "sys.stdout.write(repr(bad))\n"
        "sys.exit(1 if bad else 0)\n"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, (
        f"itemactions pulled in a protocol layer: {proc.stdout} {proc.stderr}"
    )


def test_folderactions_no_protocol_import() -> None:
    """Import-guard: the shared folder-action module pulls in no EAS, EWS or web module.

    Fresh interpreter, as above: this process has imported those layers already.
    """
    code = (
        "import sys\n"
        "import pyexchangeserver.folderactions  # noqa: F401\n"
        "bad = sorted(\n"
        "    m for m in sys.modules\n"
        "    if m.split('.')[:2] in (['pyexchangeserver', x] for x in ('eas', 'ews', 'web'))\n"
        ")\n"
        "sys.stdout.write(repr(bad))\n"
        "sys.exit(1 if bad else 0)\n"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, (
        f"folderactions pulled in a protocol layer: {proc.stdout} {proc.stderr}"
    )


def test_appointments_no_protocol_import() -> None:
    """Import-guard: the shared calendar-save module pulls in no EAS, EWS or web module.

    Fresh interpreter, as above: this process has imported those layers already.
    """
    code = (
        "import sys\n"
        "import pyexchangeserver.appointments  # noqa: F401\n"
        "bad = sorted(\n"
        "    m for m in sys.modules\n"
        "    if m.split('.')[:2] in (['pyexchangeserver', x] for x in ('eas', 'ews', 'web'))\n"
        ")\n"
        "sys.stdout.write(repr(bad))\n"
        "sys.exit(1 if bad else 0)\n"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, (
        f"appointments pulled in a protocol layer: {proc.stdout} {proc.stderr}"
    )


def test_outgoing_no_protocol_import() -> None:
    """Import-guard: the shared send module pulls in no EAS, EWS or web module.

    Fresh interpreter, as above: this process has imported those layers already. The one thing
    allowed is ``eas.notify``, the shared notification bus ``smtp.submission`` has always imported
    (with the empty ``eas`` package above it).
    """
    code = (
        "import sys\n"
        "import pyexchangeserver.outgoing  # noqa: F401\n"
        "bad = sorted(\n"
        "    m for m in sys.modules\n"
        "    if m.split('.')[:2] in (['pyexchangeserver', x] for x in ('eas', 'ews', 'web'))\n"
        "    and m not in ('pyexchangeserver.eas', 'pyexchangeserver.eas.notify')\n"
        ")\n"
        "sys.stdout.write(repr(bad))\n"
        "sys.exit(1 if bad else 0)\n"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"outgoing pulled in a protocol layer: {proc.stdout} {proc.stderr}"
