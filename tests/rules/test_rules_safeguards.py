"""The safeguards of the rules that send mail (docs/rules-editor.md: T5-T9, T15) at delivery."""

from __future__ import annotations

import json
import logging
from email.message import EmailMessage
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.config import Config
from pyexchangeserver.delivery import deliver
from pyexchangeserver.rules import editor, safeguards
from pyexchangeserver.rules.editor import RuleSpec
from pyexchangeserver.store import (
    Item,
    Mailbox,
    SpecialFolder,
    create_db_engine,
    create_item,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)
from pyexchangeserver.store.models import MailDomain, OutboundMessage
from pyexchangeserver.store.service import folder_by_role
from rule_sends import settle_rule_sends

ALICE = "alice@example.com"


@pytest.fixture
def factory(tmp_path: Path) -> sessionmaker[Session]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'rules.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ALICE, "pw", display_name="Alice")
        create_user(session, "bob@example.com", "pw", display_name="Bob")
        session.add(MailDomain(name="example.com"))
    return factory


def _alice(session: Session) -> Mailbox:
    return session.execute(
        select(Mailbox).where(Mailbox.owner.has(primary_address=ALICE))
    ).scalar_one()


def _mail(subject: str = "hello", extra: dict[str, str] | None = None) -> bytes:
    msg = EmailMessage()
    msg["From"] = "sender@remote.example"
    msg["To"] = ALICE
    msg["Subject"] = subject
    msg["Message-ID"] = f"<{uuid4().hex}@remote.example>"
    for key, value in (extra or {}).items():
        msg[key] = value
    msg.set_content("body")
    return msg.as_bytes()


def _rule(session: Session, mailbox: Mailbox, **fields: Any) -> None:
    spec = RuleSpec(name="r", match_all=True, **fields)
    cleaned, problems = editor.validate(session, mailbox, spec, redirect_ok=True)
    assert problems == [], problems
    editor.create_rule(session, mailbox, cleaned)
    session.flush()


def _queued(session: Session) -> list[OutboundMessage]:
    return list(session.scalars(select(OutboundMessage)))


def test_forward_made_in_the_editor_is_sent(factory: sessionmaker[Session]) -> None:
    with session_scope(factory) as session:
        mailbox = _alice(session)
        _rule(session, mailbox, forward=("away@example.net",))
        deliver(session, mailbox, _mail())
        settle_rule_sends(session, factory)
        (row,) = _queued(session)
        assert json.loads(row.envelope_to) == ["away@example.net"]


def test_redirect_made_in_the_editor_is_sent_under_srs(factory: sessionmaker[Session]) -> None:
    config = Config(srs_secret="s", srs_domain="example.com")
    with session_scope(factory) as session:
        mailbox = _alice(session)
        _rule(session, mailbox, redirect=("away@example.net",))
        deliver(session, mailbox, _mail(), config=config)
        settle_rule_sends(session, factory, config=config)
        (row,) = _queued(session)
        assert row.envelope_from != ALICE and row.envelope_from.endswith("@example.com")


def test_forward_as_attachment_and_other_actions(factory: sessionmaker[Session]) -> None:
    with session_scope(factory) as session:
        mailbox = _alice(session)
        archive = folder_by_role(session, mailbox.id, SpecialFolder.JUNK)  # any own folder
        assert archive is not None
        _rule(
            session,
            mailbox,
            forward_attachment=("away@example.net",),
            mark_read=True,
            categories=("Red",),
            copy_fid=archive.fid,
        )
        item = deliver(session, mailbox, _mail())
        settle_rule_sends(session, factory)
        assert item.is_read is True
        assert len(_queued(session)) == 1


def test_reply_template_from_own_drafts(factory: sessionmaker[Session]) -> None:
    with session_scope(factory) as session:
        mailbox = _alice(session)
        drafts = folder_by_role(session, mailbox.id, SpecialFolder.DRAFTS)
        assert drafts is not None
        create_item(session, folder=drafts, subject="Away", body="I am away")
        session.flush()
        (item_id, _subject), *_ = editor.own_drafts(session, mailbox)
        _rule(session, mailbox, reply_template=item_id)
        deliver(session, mailbox, _mail())
        settle_rule_sends(session, factory)
        (row,) = _queued(session)
        assert json.loads(row.envelope_to) == ["sender@remote.example"]
        # a template id of another mailbox is not offered (T17)
        bob = session.execute(
            select(Mailbox).where(Mailbox.owner.has(primary_address="bob@example.com"))
        ).scalar_one()
        bob_drafts = folder_by_role(session, bob.id, SpecialFolder.DRAFTS)
        assert bob_drafts is not None
        create_item(session, folder=bob_drafts, subject="Bobs", body="secret")
        session.flush()
        (foreign, _), *_ = editor.own_drafts(session, bob)
        _, problems = editor.validate(
            session,
            mailbox,
            RuleSpec(name="r", match_all=True, reply_template=foreign),
            redirect_ok=True,
        )
        assert problems


def test_junk_is_never_sent_on(factory: sessionmaker[Session]) -> None:
    """Stamped spam, and mail an earlier rule filed into Junk (T6)."""
    with session_scope(factory) as session:
        mailbox = _alice(session)
        junk = folder_by_role(session, mailbox.id, SpecialFolder.JUNK)
        assert junk is not None
        _rule(session, mailbox, forward=("away@example.net",))
        deliver(session, mailbox, _mail(extra={"X-Spam-Status": "Yes, score=9.00"}))
        settle_rule_sends(session, factory)
        assert _queued(session) == []
        deliver(session, mailbox, _mail())
        settle_rule_sends(session, factory)
        assert len(_queued(session)) == 1  # the control: ordinary mail is forwarded


def test_rule_that_files_into_junk_first_does_not_forward(
    factory: sessionmaker[Session],
) -> None:
    with session_scope(factory) as session:
        mailbox = _alice(session)
        junk = folder_by_role(session, mailbox.id, SpecialFolder.JUNK)
        assert junk is not None
        _rule(session, mailbox, move_fid=junk.fid, forward=("away@example.net",))
        deliver(session, mailbox, _mail())
        settle_rule_sends(session, factory)
        assert _queued(session) == []


def test_reply_is_not_sent_for_spam(factory: sessionmaker[Session]) -> None:
    with session_scope(factory) as session:
        mailbox = _alice(session)
        drafts = folder_by_role(session, mailbox.id, SpecialFolder.DRAFTS)
        assert drafts is not None
        create_item(session, folder=drafts, subject="Away", body="I am away")
        session.flush()
        (item_id, _s), *_ = editor.own_drafts(session, mailbox)
        _rule(session, mailbox, reply_template=item_id)
        deliver(session, mailbox, _mail(extra={"X-Spam-Status": "Yes"}))
        settle_rule_sends(session, factory)
        assert _queued(session) == []


def test_outside_switch_skips_at_delivery_a_rule_written_before(
    factory: sessionmaker[Session],
) -> None:
    with session_scope(factory) as session:
        mailbox = _alice(session)
        _rule(session, mailbox, forward=("away@example.net", "bob@example.com"))
        domain = session.scalar(select(MailDomain).where(MailDomain.name == "example.com"))
        assert domain is not None
        domain.allow_outside_forwarding = False  # the switch flips afterwards
        session.flush()
        deliver(session, mailbox, _mail())
        settle_rule_sends(session, factory)
        sent = [r for r in _queued(session) if json.loads(r.envelope_to)]
        recipients = {a for r in sent for a in json.loads(r.envelope_to)}
        assert "away@example.net" not in recipients


def test_hourly_cap_skips_and_logs_once(
    factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(safeguards, "HOURLY_SEND_CAP", 2)
    safeguards._capped.clear()
    caplog.set_level(logging.WARNING, logger="pyexchangeserver.rules.safeguards")
    with session_scope(factory) as session:
        mailbox = _alice(session)
        _rule(session, mailbox, forward=("away@example.net",))
        for n in range(5):
            deliver(session, mailbox, _mail(subject=f"m{n}"))
            settle_rule_sends(session, factory)
        assert len(_queued(session)) == 2
    assert sum("hourly cap" in r.message for r in caplog.records) == 1


def test_destination_validation_and_idn() -> None:
    assert safeguards.normalize_destination(" Away@Bücher.example ") == (
        "Away@xn--bcher-kva.example"
    )
    for bad in (
        "",
        "a@b",
        "a@example.net,b@example.net",
        "a@example.net;b@example.net",
        "a@example.net\nb@example.net",
        "a@example.net\x00",
        '"a"@example.net',
        "<a@example.net>",
        "a@@example.net",
        "a@example.net.",
        "a" * 65 + "@example.net",
        "a@" + "b" * 250 + ".net",
        None,
    ):
        with pytest.raises(safeguards.RuleProblemError):
            safeguards.normalize_destination(bad)


def test_own_address_and_alias_refused(factory: sessionmaker[Session]) -> None:
    from pyexchangeserver.store import add_alias, user_by_address

    with session_scope(factory) as session:
        mailbox = _alice(session)
        owner = user_by_address(session, ALICE)
        assert owner is not None
        add_alias(session, owner, "ally@example.com")
        for own in (ALICE, "ALICE@example.com", "ally@example.com"):
            with pytest.raises(safeguards.RuleProblemError):
                safeguards.check_destinations(session, mailbox, "forward", [own])


def test_destination_caps(factory: sessionmaker[Session]) -> None:
    with session_scope(factory) as session:
        mailbox = _alice(session)
        many = tuple(f"u{i}@example.net" for i in range(6))
        _, problems = editor.validate(
            session, mailbox, RuleSpec(name="r", match_all=True, forward=many), redirect_ok=True
        )
        assert problems
        for n in range(4):
            _rule(session, mailbox, forward=tuple(f"r{n}u{i}@example.net" for i in range(5)))
        with pytest.raises(safeguards.RuleProblemError):
            _rule_over = RuleSpec(name="r", match_all=True, forward=("z@example.net",))
            cleaned, _p = editor.validate(session, mailbox, _rule_over, redirect_ok=True)
            editor.create_rule(session, mailbox, cleaned)
            safeguards.check_mailbox_cap(session, mailbox)


def _inbox_texts(session: Session, mailbox: Mailbox) -> list[str]:
    inbox = folder_by_role(session, mailbox.id, SpecialFolder.INBOX)
    assert inbox is not None
    return [
        (item.mime_blob or b"").decode()
        for item in session.scalars(select(Item).where(Item.folder_id == inbox.id))
    ]


def test_mail_to_the_servers_own_users_does_not_use_up_the_hourly_cap(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(safeguards, "HOURLY_SEND_CAP", 2)
    safeguards._capped.clear()
    with session_scope(factory) as session:
        mailbox = _alice(session)
        _rule(session, mailbox, forward=("bob@example.com",))
        for n in range(5):
            deliver(session, mailbox, _mail(subject=f"m{n}"))
            settle_rule_sends(session, factory)
        assert len(_queued(session)) == 5  # every one went, none counted
        assert safeguards.sent_this_hour(session, mailbox) == 0


def test_the_owner_is_told_once_an_hour_that_the_cap_was_reached(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(safeguards, "HOURLY_SEND_CAP", 2)
    safeguards._capped.clear()
    with session_scope(factory) as session:
        mailbox = _alice(session)
        _rule(session, mailbox, forward=("away@example.net", "bob@example.com"))
        for n in range(5):
            deliver(session, mailbox, _mail(subject=f"m{n}"))
            settle_rule_sends(session, factory)
        mails = _inbox_texts(session, mailbox)
        notes = [m for m in mails if "X-Pyexchange-Notice: sending-cap" in m]
        assert len(notes) == 1 and "hourly limit" in notes[0]
        assert len(mails) == 6  # the five messages and one notice
        # the notice was not carried out by the rule (hooks off) and nothing was queued for it
        assert all("hourly limit" not in (r.compose_spec or "") for r in _queued(session))
        assert {a for r in _queued(session) for a in json.loads(r.envelope_to)} <= {
            "away@example.net",
            "bob@example.com",
        }


def test_with_outside_forwarding_off_a_destination_must_be_a_user_or_alias(
    factory: sessionmaker[Session],
) -> None:
    """A hosted domain is not enough: an address there that no mailbox answers to is mail that
    leaves (a bounce, or a catch-all), so it is refused at write and skipped at delivery."""
    with session_scope(factory) as session:
        mailbox = _alice(session)
        domain = session.scalar(select(MailDomain).where(MailDomain.name == "example.com"))
        assert domain is not None
        domain.allow_outside_forwarding = False
        session.flush()
        _, problems = editor.validate(
            session,
            mailbox,
            RuleSpec(name="r", match_all=True, forward=("nobody@example.com",)),
            redirect_ok=True,
        )
        assert any("outside" in p for p in problems)
        ok, problems = editor.validate(
            session,
            mailbox,
            RuleSpec(name="r", match_all=True, forward=("bob@example.com",)),
            redirect_ok=True,
        )
        assert problems == [] and ok.forward == ("bob@example.com",)


def test_with_outside_forwarding_off_delivery_skips_an_address_nobody_answers_to(
    factory: sessionmaker[Session],
) -> None:
    with session_scope(factory) as session:
        mailbox = _alice(session)
        _rule(session, mailbox, forward=("nobody@example.com", "bob@example.com"))
        domain = session.scalar(select(MailDomain).where(MailDomain.name == "example.com"))
        assert domain is not None
        domain.allow_outside_forwarding = False
        session.flush()
        deliver(session, mailbox, _mail())
        settle_rule_sends(session, factory)
        sent = {a for r in _queued(session) for a in json.loads(r.envelope_to)}
        assert "nobody@example.com" not in sent
        assert len(_queued(session)) == 1  # the forward to bob, a local user


@pytest.mark.parametrize(
    "bad",
    ["a@192.0.2.1", "a@203.0.113.9", "a@123.456", "a@1.2.3.4.5", "a@example.123", "a@0x7f.1"],
)
def test_a_destination_at_an_ip_address_or_a_number_is_refused(bad: str) -> None:
    with pytest.raises(safeguards.RuleProblemError):
        safeguards.normalize_destination(bad)


def test_numbers_inside_a_real_domain_are_fine() -> None:
    assert safeguards.normalize_destination("a@mail1.example.net") == "a@mail1.example.net"
    assert safeguards.normalize_destination("a@123.example.net") == "a@123.example.net"
