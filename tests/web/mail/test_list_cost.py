"""The message list reads a big folder from one index, never from the table's rows.

A message's whole body sits in the ``item`` row before ``body_preview`` and ``created_at``: a list
that reads those from the table walks every body's overflow pages (7,000 messages of 40 KB read
300 MB, seven seconds on a small machine with a cold cache). ``ix_item_list`` covers the list, so
the work is pinned by the plans of its statements: the folder's rows come from that index alone.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import event, insert, select

from pyexchangeserver.store import Item, SpecialFolder, session_scope
from pyexchangeserver.store.service import folder_by_role
from pyexchangeserver.web.apps.mail import model

SIZE = 699
BODY = "<p>" + "lorem ipsum " * 3000 + "</p>"  # 36 KB: well past a page, so it overflows
#: the list's statements: the folder's rows, its count, the conversation counts, the page's people,
#: flags and files -- a page costs a handful of statements however big the folder is
MAX_STATEMENTS = 8


def _fill(harness, mail, folder_id: int) -> None:  # noqa: ANN001
    start = datetime(2026, 1, 1, tzinfo=UTC)
    with session_scope(harness.factory) as session:
        session.execute(
            insert(Item),
            [
                {
                    "mailbox_id": mail.mailbox_id,
                    "folder_id": folder_id,
                    "mid": 200_000 + n,
                    "message_class": "IPM.Note",
                    "added_to_folder_cn": 1,
                    "change_number": 1 + n,
                    "subject": f"{'Re: ' if n % 3 else ''}Topic {n // 3}",
                    "is_read": n % 4 == 0,
                    "size": len(BODY),
                    "date_received": start + timedelta(minutes=n),
                    "body": BODY,
                    "body_preview": f"preview {n}",
                    "conversation_id": f"conv{n // 3:08x}",
                }
                for n in range(SIZE)
            ],
        )


async def test_a_page_of_a_big_folder_is_read_from_the_list_index_alone(mail_web) -> None:
    harness, mail = mail_web
    with session_scope(harness.factory) as session:
        inbox = folder_by_role(session, mail.mailbox_id, SpecialFolder.INBOX)
        assert inbox is not None
        inbox_id, inbox_fid = inbox.id, inbox.fid
    _fill(harness, mail, inbox_id)
    after = model.Cursor(datetime(2026, 1, 1, tzinfo=UTC) + timedelta(minutes=SIZE - 60), 0)

    for threaded in (False, True):
        for cursor in (None, after):
            with session_scope(harness.factory) as session:
                scope = model.folder_scope(session, mail.mailbox_id, str(inbox_fid))
                assert scope is not None
                statements: list[tuple[str, tuple]] = []

                @event.listens_for(session.get_bind(), "before_cursor_execute")
                def record(conn, cur, statement, parameters, ctx, many, into=statements):  # noqa: ANN001, ARG001
                    into.append((statement, parameters))

                try:
                    page = model.list_messages(
                        session, mail.mailbox_id, scope, after=cursor, threaded=threaded
                    )
                finally:
                    event.remove(session.get_bind(), "before_cursor_execute", record)
                assert len(page.messages) == model.PAGE_SIZE
                assert len(statements) <= MAX_STATEMENTS, [s for s, _p in statements]
                connection = session.connection()
                for statement, parameters in statements:
                    if "FROM item " not in statement or "JOIN attachment" in statement:
                        continue
                    plan = " | ".join(
                        str(row[3])
                        for row in connection.exec_driver_sql(
                            "EXPLAIN QUERY PLAN " + statement, parameters
                        )
                    )
                    if "item.conversation_id IN" in statement:
                        continue  # the page's conversations only: a few index probes
                    # the folder's rows (and their count) come from the covering index; the
                    # threaded page's second step reads its own 50 rows by id
                    assert (
                        "COVERING INDEX ix_item_list" in plan
                        or "SEARCH item USING INTEGER PRIMARY KEY" in plan
                    ), plan
                    assert "SCAN item" not in plan, plan
                    for other in (
                        "ix_item_folder_id",
                        "ix_item_mailbox_id",
                        "ix_item_folder_change",
                    ):
                        assert other not in plan, plan
        with session_scope(harness.factory) as session:
            scope = model.folder_scope(session, mail.mailbox_id, str(inbox_fid))
            assert scope is not None
            page = model.list_messages(session, mail.mailbox_id, scope, threaded=threaded)
            assert page.total == SIZE
            newest = session.scalar(select(Item.subject).where(Item.mid == 200_000 + SIZE - 1))
            assert page.messages[0].subject == newest
            if threaded:
                assert page.messages[0].count == 3 and page.messages[0].conversation_id
