"""Round-trip test for OutboundMessage.recipient_status."""

from __future__ import annotations

import json
from pathlib import Path

from sqlalchemy import select

from pyexchangeserver.store import (
    OutboundMessage,
    OutboundState,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)


def test_recipient_status_round_trips(tmp_path: Path) -> None:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'outbound.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)

    with session_scope(factory) as session:
        user = create_user(session, "alice@example.com", "pw")
        assert user.mailbox is not None
        mailbox_id = user.mailbox.id

        status = {
            "carol@remote.example": {"state": "sent", "code": 250, "diag": None},
            "dave@remote.example": {"state": "failed", "code": 550, "diag": "no such user"},
        }
        session.add(
            OutboundMessage(
                mailbox_id=mailbox_id,
                envelope_from="alice@example.com",
                envelope_to=json.dumps(["carol@remote.example", "dave@remote.example"]),
                mime_blob=b"From: alice@example.com\r\n\r\nhi",
                state=OutboundState.QUEUED,
                recipient_status=json.dumps(status),
            )
        )
        session.add(
            OutboundMessage(
                mailbox_id=mailbox_id,
                envelope_from="alice@example.com",
                envelope_to=json.dumps(["erin@remote.example"]),
                mime_blob=b"From: alice@example.com\r\n\r\nhi again",
                state=OutboundState.QUEUED,
            )
        )

    with session_scope(factory) as session:
        messages = session.scalars(select(OutboundMessage).order_by(OutboundMessage.id)).all()
        assert len(messages) == 2

        with_status, without_status = messages
        assert with_status.recipient_status is not None
        assert json.loads(with_status.recipient_status) == status

        # A row inserted without recipient_status reads back as None — the
        # legacy/default shape the relay treats as "every recipient pending".
        assert without_status.recipient_status is None
