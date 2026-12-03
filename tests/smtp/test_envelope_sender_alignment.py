"""``submit()``'s envelope-sender derivation for an owned alias (SPF alignment).

:func:`enforce_send_identity` already lets a From the caller owns (primary or
alias) pass untouched — see ``tests/smtp/test_smtp_pipeline.py``'s
``test_send_mail_matching_from_and_alias_pass_untouched``. But until now
``submit()`` unconditionally pinned the SMTP envelope sender to
``mailbox.owner.primary_address`` regardless of that From, so an alias in a
different DNS domain (e.g. ``a@example.net`` for the owner of
``alex@example.org``) always went out ``MAIL FROM: <primary>`` — SPF-misaligned
with the From domain, so DMARC failed at the receiver even for a perfectly
legitimate, server-vouched send. :func:`pyexchangeserver.smtp.submission._aligned_envelope_sender`
is the fix: when the message's own From resolves (via ``user_by_address``) to
the SAME user that owns the submitting mailbox, THAT address becomes the
envelope sender instead — DMARC needs only one aligned mechanism (SPF or
DKIM), so this is the cheap alternative to per-alias-domain DKIM signing.

Exercised directly against :func:`submit`, not through a protocol surface,
since the derivation lives entirely inside ``submit()`` as defense in depth
(other callers besides EAS/MSA/EWS never run ``enforce_send_identity`` at
all) — this file is deliberately protocol-agnostic.
"""

from __future__ import annotations

from email.message import EmailMessage

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.smtp.submission import submit
from pyexchangeserver.store import (
    Mailbox,
    OutboundMessage,
    User,
    UserAddress,
    create_user,
    session_scope,
    set_delegate,
)


def _raw(*, from_: str, sender: str | None = None, to: str = "carol@remote.example") -> bytes:
    msg = EmailMessage()
    msg["From"] = from_
    if sender is not None:
        msg["Sender"] = sender
    msg["To"] = to
    msg["Subject"] = "hi"
    msg.set_content("body")
    return msg.as_bytes()


def _mailbox(session: Session, user: User) -> Mailbox:
    box = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
    assert box is not None
    return box


def _submit_and_get_sender(
    session: Session, mailbox: Mailbox, raw: bytes, *, envelope_from: str | None = None
) -> str:
    """The envelope_from actually persisted on the queued OutboundMessage.

    Takes `envelope_from` explicitly rather than **kwargs: the only knob these
    tests vary is the explicit-override path, and an untyped kwargs bag hides
    a real signature mismatch from `ty` behind a blanket type: ignore.
    """
    message = submit(session, mailbox, raw, save_to_sent=False, envelope_from=envelope_from)
    session.flush()
    row = session.get(OutboundMessage, message.id)
    assert row is not None
    return row.envelope_from


def test_owned_alias_from_becomes_envelope_sender(factory: sessionmaker[Session]) -> None:
    """A From naming the owner's ALIAS (a UserAddress row, different domain
    included) becomes the SMTP envelope sender, aligning SPF with that
    domain — the whole point of this change."""
    with session_scope(factory) as session:
        alice = create_user(session, "alex@example.org", "pw")
        session.add(UserAddress(user_id=alice.id, address="a@example.net"))
        mailbox = _mailbox(session, alice)
        raw = _raw(from_="a@example.net")
        sender = _submit_and_get_sender(session, mailbox, raw)
    assert sender == "a@example.net"


def test_owned_primary_from_still_envelope_sender(factory: sessionmaker[Session]) -> None:
    """Regression fence: a From naming the owner's PRIMARY address (today's
    only case) keeps yielding the primary address as envelope sender."""
    with session_scope(factory) as session:
        alice = create_user(session, "alice@example.com", "pw")
        mailbox = _mailbox(session, alice)
        raw = _raw(from_="alice@example.com")
        sender = _submit_and_get_sender(session, mailbox, raw)
    assert sender == "alice@example.com"


def test_from_naming_another_user_falls_back_to_primary(factory: sessionmaker[Session]) -> None:
    """A From naming a DIFFERENT, unrelated user's address is not this
    mailbox's to assert — the derivation must not trust it; falls back to
    the owner's primary exactly as before this existed."""
    with session_scope(factory) as session:
        alice = create_user(session, "alice@example.com", "pw")
        create_user(session, "bob@example.com", "pw")
        mailbox = _mailbox(session, alice)
        raw = _raw(from_="bob@example.com")
        sender = _submit_and_get_sender(session, mailbox, raw)
    assert sender == "alice@example.com"


def test_unresolvable_from_falls_back_to_primary(factory: sessionmaker[Session]) -> None:
    """A From that resolves to no local user at all (never provisioned) falls
    back to the owner's primary address."""
    with session_scope(factory) as session:
        alice = create_user(session, "alice@example.com", "pw")
        mailbox = _mailbox(session, alice)
        raw = _raw(from_="nobody@nowhere.example")
        sender = _submit_and_get_sender(session, mailbox, raw)
    assert sender == "alice@example.com"


def test_explicit_envelope_from_wins_over_alias_derivation(factory: sessionmaker[Session]) -> None:
    """An explicit ``envelope_from=`` (e.g. the rules engine's SRS-rewritten
    redirect address) always wins outright — no derivation runs at all, even
    when the From is an alias that would otherwise qualify."""
    with session_scope(factory) as session:
        alice = create_user(session, "alex@example.org", "pw")
        session.add(UserAddress(user_id=alice.id, address="a@example.net"))
        mailbox = _mailbox(session, alice)
        raw = _raw(from_="a@example.net")
        sender = _submit_and_get_sender(
            session, mailbox, raw, envelope_from="srs-rewritten@example.org"
        )
    assert sender == "srs-rewritten@example.org"


def test_send_on_behalf_keeps_delegate_as_envelope_sender(factory: sessionmaker[Session]) -> None:
    """The send-on-behalf shape ([MS-OXWSDLGM], From=owner + Sender=delegate)
    keeps today's behaviour: the message submits through the DELEGATE's own
    mailbox (exactly as EAS SendMail/the MSA do after ``enforce_send_identity``
    stamps Sender=caller), so the derivation must not redirect the grantor's
    bounces to the delegate's mailbox merely because the delegate happens to
    also own the From address's mailbox relationship."""
    with session_scope(factory) as session:
        boss = create_user(session, "boss@example.com", "pw")
        alice = create_user(session, "alice@example.com", "pw")
        assert boss.mailbox is not None
        set_delegate(session, boss.mailbox, alice, can_send_on_behalf=True)
        delegate_mailbox = _mailbox(session, alice)
        raw = _raw(from_="boss@example.com", sender="alice@example.com")
        sender = _submit_and_get_sender(session, delegate_mailbox, raw)
    assert sender == "alice@example.com"


def test_sender_header_naming_another_user_blocks_alias_derivation(
    factory: sessionmaker[Session],
) -> None:
    """Direct unit coverage of the send-on-behalf SIGNAL itself: even when the
    From resolves to the very user who owns the submitting mailbox (so the
    ownership check alone would pass), a Sender header resolving to a
    DIFFERENT user marks the message as a send-on-behalf composition and
    blocks the alias-derived envelope sender — the caller falls back to the
    primary address."""
    with session_scope(factory) as session:
        alice = create_user(session, "alex@example.org", "pw")
        session.add(UserAddress(user_id=alice.id, address="a@example.net"))
        create_user(session, "bob@example.com", "pw")
        mailbox = _mailbox(session, alice)
        raw = _raw(from_="a@example.net", sender="bob@example.com")
        sender = _submit_and_get_sender(session, mailbox, raw)
    assert sender == "alex@example.org"
