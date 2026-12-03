"""EAS ``email:ReplyTo`` ([MS-ASEMAIL] 2.2.2.66) comes from the Reply-To header.

Delivery stores the header as REPLY_TO rows; the item serves them semicolon-joined, and a
message with no Reply-To carries no element at all.
"""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import select

from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.dataclasses.email import serialize_email
from pyexchangeserver.store import (
    Mailbox,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)


def _served(tmp_path: Path, *headers: str) -> dict[str, str]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'rt.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw")
    raw = "\r\n".join(
        ["From: carol@remote.example", "To: alice@example.com", "Subject: s", *headers, "", "b", ""]
    ).encode()
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        item = deliver(session, mailbox, raw)
        app = serialize_email(item, [])
        return {c.tag: (c.text or "") for c in app.children if c.ns == "Email"}


def test_t1_reply_to_header_is_served(tmp_path: Path) -> None:
    served = _served(tmp_path, 'Reply-To: "Dev List" <dev@lists.example>, ops@lists.example')
    assert served["ReplyTo"] == "Dev List <dev@lists.example>; ops@lists.example"


def test_t1_no_reply_to_header_serves_no_element(tmp_path: Path) -> None:
    assert "ReplyTo" not in _served(tmp_path)
