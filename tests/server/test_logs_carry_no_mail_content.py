"""No log line carries a Subject, a sender's display name or a body.

The admin Logs panel prints the journal, and an outside sender can force a delivery warning (an
undecodable ``winmail.dat``). The three delivery lines that named the Subject (TNEF stored
unparsed, rule evaluation failed, delivery hook failed) now name the Message-ID's hash instead.
The test delivers hostile mail through every path that logs and greps everything logged."""

from __future__ import annotations

import base64
import logging

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.delivery import deliver
from pyexchangeserver.store import Mailbox, create_user, session_scope

SUBJECT = "Your test results are positive"
DISPLAY = "Dr Quentin Marrowbone"
BODY = "the diagnosis is HIDDEN-BODY-MARKER"
MARKERS = (SUBJECT, "Marrowbone", "HIDDEN-BODY-MARKER", "test results")


def _hostile(*, tnef: bool) -> bytes:
    head = (
        f"From: {DISPLAY} <doctor@elsewhere.invalid>\r\nTo: kid@example.invalid\r\n"
        f"Subject: {SUBJECT}\r\nMessage-ID: <hostile-1@elsewhere.invalid>\r\n"
        "MIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary=b\r\n\r\n"
    )
    text = f"--b\r\nContent-Type: text/plain\r\n\r\n{BODY}\r\n"
    junk = base64.b64encode(b"not tnef at all").decode()
    tnef_part = (
        "--b\r\nContent-Type: application/ms-tnef; name=winmail.dat\r\n"
        "Content-Disposition: attachment; filename=winmail.dat\r\n"
        f"Content-Transfer-Encoding: base64\r\n\r\n{junk}\r\n"
    )
    return (head + text + (tnef_part if tnef else "") + "--b--\r\n").encode()


def _deliver(factory: sessionmaker[Session], raw: bytes) -> None:
    with session_scope(factory) as session:
        if session.scalar(select(Mailbox)) is None:
            create_user(session, "kid@example.invalid", "pw")
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        deliver(session, mailbox, raw)


def _everything_logged(caplog: pytest.LogCaptureFixture) -> str:
    return "\n".join(caplog.text.splitlines() + [r.getMessage() for r in caplog.records]) + "".join(
        str(r.exc_text or "") for r in caplog.records
    )


def _assert_clean(caplog: pytest.LogCaptureFixture) -> None:
    text = _everything_logged(caplog)
    for marker in MARKERS:
        assert marker not in text, marker


def test_an_undecodable_winmail_dat_does_not_log_the_subject(
    factory: sessionmaker[Session], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    _deliver(factory, _hostile(tnef=True))
    warnings = [r.getMessage() for r in caplog.records if "TNEF" in r.getMessage()]
    assert len(warnings) == 1 and "stored unparsed" in warnings[0]
    assert "doctor@elsewhere.invalid" in warnings[0]  # the address stays: who to ask
    assert "message " in warnings[0]  # and a stable handle for the message
    _assert_clean(caplog)


def test_a_failing_rule_pass_does_not_log_the_subject(
    factory: sessionmaker[Session],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom(*a: object, **k: object) -> None:
        raise RuntimeError("rules broke")

    monkeypatch.setattr("pyexchangeserver.rules.engine.maybe_apply_rules", boom)
    caplog.set_level(logging.DEBUG)
    _deliver(factory, _hostile(tnef=False))
    assert "inbox-rule evaluation failed" in caplog.text
    _assert_clean(caplog)


def test_a_failing_delivery_hook_does_not_log_the_subject(
    factory: sessionmaker[Session],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom(*a: object, **k: object) -> None:
        raise RuntimeError("hook broke")

    monkeypatch.setattr("pyexchangeserver.oof.maybe_oof_reply", boom)
    caplog.set_level(logging.DEBUG)
    _deliver(factory, _hostile(tnef=False))
    assert "delivery hook failed" in caplog.text
    _assert_clean(caplog)


def test_the_handle_is_a_hash_of_the_message_id_not_the_id_itself(
    factory: sessionmaker[Session], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)
    _deliver(factory, _hostile(tnef=True))
    assert "hostile-1@elsewhere" not in caplog.text


def test_the_ews_search_text_is_logged_at_debug_only(caplog: pytest.LogCaptureFixture) -> None:
    """The one other line that echoed what a person typed: the EWS FindItem query."""
    from xml.etree.ElementTree import Element, SubElement

    from pyexchangeserver.ews.operations import finditem

    request = Element("FindItem")
    restriction = SubElement(request, "Restriction")
    SubElement(restriction, "Contains").text = "HIDDEN-BODY-MARKER"
    caplog.set_level(logging.INFO)
    finditem._log_find_item(request, "subject:HIDDEN-BODY-MARKER", ["HIDDEN-BODY-MARKER:"])
    assert "FindItem query of 26 characters" in caplog.text
    assert "HIDDEN-BODY-MARKER" not in caplog.text
    caplog.clear()
    caplog.set_level(logging.DEBUG)
    finditem._log_find_item(request, "subject:HIDDEN-BODY-MARKER", [])
    assert "HIDDEN-BODY-MARKER" in caplog.text  # a person debugging asked for it
