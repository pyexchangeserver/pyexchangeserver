"""Create the scratch database: two accounts, and what a scenario needs already stored (the message
a SmartReply / SmartForward answers, the draft a SendItem sends, the messages a CopyItem, a flag or
a delete acts on). Not product code; it writes only the harness's own database, through the
server's own store functions."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from common import ALICE, BOB, CAROL, PASSWORD, WARM_MIB, build_mime
from sqlalchemy import select

from pyexchangeserver.delivery import deliver
from pyexchangeserver.store import (
    Mailbox,
    SpecialFolder,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

SOURCE_REPLY_ID = "<send1-source-reply@example.invalid>"
SOURCE_FORWARD_ID = "<send1-source-forward@example.invalid>"
SOURCE_FORWARD_WARM_ID = "<send1-source-forward-warm@example.invalid>"


def main() -> int:
    database, scenario, attach_mib = Path(sys.argv[1]), sys.argv[2], float(sys.argv[3])
    engine = create_db_engine(f"sqlite+pysqlite:///{database}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        users = {
            address: create_user(session, address, PASSWORD[address], display_name=name)
            for address, name in ((ALICE, "Alice"), (BOB, "Bob"))
        }
    with session_scope(factory) as session:
        alice = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == users[ALICE].id))
        assert alice is not None
        if scenario == "eas_smartreply":
            mime = build_mime(
                0,
                sender=f"Bob <{BOB}>",
                to=[f"Alice <{ALICE}>"],
                subject="Lunch on Friday?",
                text="Shall we?\n",
                message_id=SOURCE_REPLY_ID,
            )
            deliver(session, alice, mime)
        elif scenario == "eas_smartforward":
            for size, message_id in (
                (WARM_MIB, SOURCE_FORWARD_WARM_ID),
                (attach_mib, SOURCE_FORWARD_ID),
            ):
                mime = build_mime(
                    size,
                    sender=f"Bob <{BOB}>",
                    to=[f"Alice <{ALICE}>"],
                    subject="The photos",
                    seed=7,
                    message_id=message_id,
                )
                deliver(session, alice, mime)
                del mime
        elif scenario == "ews_senditem":
            for size, subject in ((WARM_MIB, "Draft warm-up"), (attach_mib, "Draft with photos")):
                mime = build_mime(
                    size,
                    sender=f"Alice <{ALICE}>",
                    to=["Carol <carol@remote.invalid>"],
                    cc=[f"Bob <{BOB}>"],
                    subject=subject,
                    seed=9,
                )
                deliver(session, alice, mime, folder_role=SpecialFolder.DRAFTS)
                del mime
        elif scenario in ("ews_copyitem", "ews_flag"):
            # a message in Alice's Inbox for the request to copy or to mark: a warm-up one and
            # the measured one
            for size, subject in ((WARM_MIB, "Copy warm-up"), (attach_mib, "Copy with photos")):
                mime = build_mime(
                    size,
                    sender=f"Bob <{BOB}>",
                    to=[f"Alice <{ALICE}>"],
                    subject=subject,
                    seed=11,
                )
                deliver(session, alice, mime)
                del mime
        elif scenario == "delete_message":
            # the same message delivered to Alice and to Bob: two copies of one body, as a message
            # sent to two local people is stored
            bob = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == users[BOB].id))
            assert bob is not None
            for size, subject in ((WARM_MIB, "Delete warm-up"), (attach_mib, "Delete with photos")):
                mime = build_mime(
                    size,
                    sender=f"Carol <{CAROL}>",
                    to=[f"Alice <{ALICE}>", f"Bob <{BOB}>"],
                    subject=subject,
                    seed=13,
                )
                deliver(session, alice, mime)
                deliver(session, bob, mime)
                del mime
    engine.dispose()
    print(json.dumps({"seeded": scenario}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
