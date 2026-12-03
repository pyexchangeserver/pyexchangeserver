"""No envelope address reaches RCPT TO holding a line break or NUL (audit of every submit path).

Every EAS/EWS send funnels into :func:`pyexchangeserver.smtp.submission.submit`: EAS SendMail /
SmartReply / SmartForward and EWS raw-``t:MimeContent`` CreateItem hand it the MIME and let it read
the recipients off the To/Cc/Bcc headers; EWS structured CreateItem and SendItem pass an explicit
``recipients`` list; the MSA passes its RCPT TO list. What the audit found:

* a header-derived address cannot hold CR/LF: the parser unfolds headers and splits on every CR/LF,
  and a decoded encoded-word that would put one in an address part reads as a space (B16-A3; the
  email package used to raise, which failed the send);
* a NUL byte *can* ride through a header into an address, so ``submit`` now drops any envelope
  address holding CR, LF or NUL, whichever way it got there.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.smtp.dsn import build_dsn
from pyexchangeserver.smtp.outbound import Disposition, OutboundRelay, RecipientOutcome
from pyexchangeserver.smtp.submission import submit
from pyexchangeserver.store import (
    Mailbox,
    OutboundMessage,
    OutboundState,
    create_user,
    session_scope,
)

_BASE = (
    b"From: alice@example.com\r\nSubject: s\r\nDate: Tue, 21 Jul 2026 09:30:00 +0000\r\n"
    b"Message-ID: <audit@example.com>\r\n"
)


def _relayed(factory: sessionmaker[Session]) -> list[str]:
    with session_scope(factory) as session:
        rows = session.scalars(select(OutboundMessage)).all()
        return [address for row in rows for address in json.loads(row.envelope_to)]


def _submit(
    factory: sessionmaker[Session], raw: bytes, recipients: list[str] | None = None
) -> None:
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw")
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        submit(session, mailbox, raw, save_to_sent=False, recipients=recipients)


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        (
            b"To: ok3@remote.example,\r\n\tok4@remote.example",
            {"ok3@remote.example", "ok4@remote.example"},
        ),
        (b"To: ok5@remote.example\n Bcc: spy@evil.example", {"ok5@remote.example"}),
        (
            b"To: ok6@remote.example\rBcc: spy@evil.example",
            {"ok6@remote.example", "spy@evil.example"},
        ),
        (
            b'To: "a\r\n b"@remote.example, ok7@remote.example',
            {'"a b"@remote.example', "ok7@remote.example"},
        ),
        (b"To: <ok9@remote.example\r\n evil@x.example>", {"ok9@remote.example"}),
        (b"To: ok2@remote.example (a\r\n b)", {"ok2@remote.example"}),
        # A NUL does ride through a header into an address: submit() drops that address.
        (b"To: ok8@remote.example\x00, fine@remote.example", {"fine@remote.example"}),
        (b'To: "x\x00y"@remote.example, fine@remote.example', {"fine@remote.example"}),
    ],
)
def test_a_header_derived_envelope_is_clean(
    factory: sessionmaker[Session], header: bytes, expected: set[str]
) -> None:
    _submit(factory, _BASE + header + b"\r\n\r\nbody\r\n")

    relayed = _relayed(factory)
    assert set(relayed) == expected
    assert not any(c in address for address in relayed for c in ("\r", "\n", "\x00"))


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        # A name that decodes to "evil CR LF Bcc: spy@evil.example": the break reads as a space, the
        # message goes to the address in the angle brackets and to nobody the name spells.
        (
            b"To: =?utf-8?q?evil=0D=0ABcc=3A_spy=40evil=2Eexample?= <ok1@remote.example>",
            ["ok1@remote.example"],
        ),
        # A whole address in an encoded word: the same, with a space where the break was (the
        # address a word with a space in it spells, as before).
        (b"To: =?utf-8?q?a=0D=0Ab=40evil=2Eexample?=", ["a b@evil.example"]),
    ],
)
def test_an_encoded_word_that_would_put_a_line_break_in_an_address_reads_as_a_space(
    factory: sessionmaker[Session], header: bytes, expected: list[str]
) -> None:
    """It used to make the email package raise (ValueError "CR or LF"), which failed the
    send -- an HTTP 500 on EWS. Exchange keeps the string and encodes it when it writes MIME, so the
    send is accepted with the break read as ONE space (``content.mime.defang_headers``): still no
    CR, LF or NUL in any envelope address and no header of the sender's making on the wire."""
    _submit(factory, _BASE + header + b"\r\n\r\nbody\r\n")

    relayed = _relayed(factory)
    assert relayed == expected
    assert not any(c in address for address in relayed for c in ("\r", "\n", "\x00"))
    with session_scope(factory) as session:
        (row,) = session.scalars(select(OutboundMessage)).all()
        names = [
            line.split(b":")[0].lower()
            for line in row.mime_blob.split(b"\r\n\r\n")[0].split(b"\r\n")
        ]
        assert b"bcc" not in names


def test_explicit_recipients_with_line_breaks_are_dropped(
    factory: sessionmaker[Session], caplog: pytest.LogCaptureFixture
) -> None:
    hostile = ["good@remote.example", "x@y.example\r\nRCPT TO:<evil@z.example>", "n@y.example\x00"]

    with caplog.at_level("WARNING", logger="pyexchangeserver.smtp.submission"):
        _submit(factory, _BASE + b"To: carol@remote.example\r\n\r\nbody\r\n", recipients=hostile)

    assert _relayed(factory) == ["good@remote.example"]
    (record,) = [r for r in caplog.records if "dropped" in r.getMessage()]
    assert "2 envelope recipient(s)" in record.getMessage()
    assert "evil" not in record.getMessage()  # a count, never the address


async def test_the_relay_refuses_a_queued_address_with_a_line_break_without_sending_it(
    factory: sessionmaker[Session],
) -> None:
    """The iMIP, auto-reply and SRS paths queue OutboundMessage rows directly (not through
    submit()); the relay is the last place to stop an address becoming a second SMTP command."""
    hostile = "x@y.example\r\nRCPT TO:<evil@z.example>"
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw")
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        session.add(
            OutboundMessage(
                mailbox_id=mailbox.id,
                envelope_from="alice@example.com",
                envelope_to=json.dumps(["good@remote.example", hostile, "nul@y.example\x00"]),
                mime_blob=_BASE + b"To: good@remote.example\r\n\r\nbody\r\n",
                state=OutboundState.QUEUED,
                next_attempt_at=datetime.now(UTC),
            )
        )
    handed: list[list[str]] = []

    async def sender(
        envelope_from: str, recipients: list[str], mime: bytes
    ) -> dict[str, RecipientOutcome]:
        handed.append(list(recipients))
        return {r: RecipientOutcome(Disposition.ACCEPTED) for r in recipients}

    await OutboundRelay(factory, sender).process_once()

    assert handed == [["good@remote.example"]]  # the other two never reached the sender
    with session_scope(factory) as session:
        row = session.scalar(select(OutboundMessage))
        assert row is not None and row.recipient_status is not None
        status = json.loads(row.recipient_status)
        assert status["good@remote.example"]["state"] == "sent"
        assert (
            status[hostile]["state"] == "failed"
            and status["nul@y.example\x00"]["state"] == "failed"
        )
        assert row.state == OutboundState.FAILED  # bounced to the sender like any refused address


def test_a_report_for_an_address_with_a_line_break_is_still_writable() -> None:
    dsn = build_dsn(
        _BASE + b"To: good@remote.example\r\n\r\nbody\r\n",
        sender="alice@example.com\r\nBcc: spy@evil.example",
        failed=[("x@y.example\r\nRCPT TO:<evil@z.example>", "553 5.1.3 invalid address")],
    )

    assert dsn is not None
    text = dsn.decode("utf-8", "replace")
    assert "\nRCPT TO:" not in text and "\nBcc: spy" not in text
