"""The in-process health checks. A thing that cannot be looked at is a warning that
says so; the queue check counts rows and never reads a message."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.adminops import healthchecks as hc
from pyexchangeserver.config import Config
from pyexchangeserver.store import OutboundMessage, OutboundState, session_scope

NOW = datetime(2026, 11, 6, 12, 0, tzinfo=UTC)


def make_cert(path: Path, *, days: float) -> None:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "mail.example.invalid")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(NOW - timedelta(days=90))
        .not_valid_after(NOW + timedelta(days=days))
        .sign(key, hashes.SHA256())
    )
    path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))


def add(factory: sessionmaker[Session], *, age: timedelta, state=OutboundState.QUEUED) -> None:  # noqa: ANN001
    with session_scope(factory) as session:
        session.add(
            OutboundMessage(
                envelope_from="a@example.invalid",
                envelope_to=json.dumps(["b@example.net"]),
                state=state,
                created_at=NOW - age,
                mime_blob=b"Subject: Private\r\n\r\nsecret body",
            )
        )


def test_queue_check_counts_and_ages_without_reading_a_message(
    factory: sessionmaker[Session],
) -> None:
    with session_scope(factory) as session:
        assert hc.queue_check(session, now=NOW).status == hc.OK
    add(factory, age=timedelta(minutes=5))
    add(factory, age=timedelta(minutes=5), state=OutboundState.FAILED)
    with session_scope(factory) as session:
        check = hc.queue_check(session, now=NOW)
    assert check.status == hc.OK and "1 waiting" in check.summary
    add(factory, age=timedelta(hours=2))
    with session_scope(factory) as session:
        assert hc.queue_check(session, now=NOW).status == hc.WARN
    add(factory, age=timedelta(hours=9))
    with session_scope(factory) as session:
        check = hc.queue_check(session, now=NOW)
    assert check.status == hc.BAD
    assert "Private" not in repr(check) and "secret" not in repr(check)


def test_certificate_days_and_an_unreadable_certificate(tmp_path: Path) -> None:
    path = tmp_path / "cert.pem"
    for days, status in ((60, hc.OK), (10, hc.WARN), (3, hc.BAD), (-1, hc.BAD)):
        make_cert(path, days=days)
        check = hc.certificate_check(Config(tls_cert=path), now=NOW)
        assert check.status == status, days
    path.write_text("not a certificate <script>", encoding="utf-8")
    check = hc.certificate_check(Config(tls_cert=path), now=NOW)
    assert check.status == hc.WARN and "<script>" not in check.summary
    missing = hc.certificate_check(Config(tls_cert=tmp_path / "nope.pem"), now=NOW)
    assert missing.status == hc.WARN
    assert hc.certificate_check(Config(), now=NOW).status == hc.INFO


def test_database_and_disk(tmp_path: Path) -> None:
    db = tmp_path / "x.db"
    db.write_bytes(b"x" * 2048)
    Path(f"{db}-wal").write_bytes(b"y" * 1024)
    config = Config(database_url=f"sqlite+pysqlite:///{db}")
    assert "3.0 KB" in hc.database_check(config).summary
    assert hc.disk_check(config).status in (hc.OK, hc.WARN, hc.BAD)
    memory = Config(database_url="sqlite+pysqlite:///:memory:")
    assert hc.database_check(memory).status == hc.INFO


def test_worst_and_rspamd() -> None:
    ok, warn = hc.Check("a", "A", hc.OK, ""), hc.Check("b", "B", hc.WARN, "")
    assert hc.worst([]) == hc.OK and hc.worst([ok, hc.Check("i", "I", hc.INFO, "")]) == hc.OK
    assert hc.worst([ok, warn]) == hc.WARN
    assert hc.worst([warn, hc.Check("c", "C", hc.BAD, "")]) == hc.BAD
    assert hc.rspamd_check(Config(), None).status == hc.INFO
    on = Config(rspamd_url="http://127.0.0.1:11333")
    assert hc.rspamd_check(on, True).status == hc.OK
    assert hc.rspamd_check(on, False).status == hc.WARN
