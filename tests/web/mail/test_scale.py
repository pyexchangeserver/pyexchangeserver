"""A 50,000-message folder pages in under 200 ms a page with flat memory."""

from __future__ import annotations

import time
import tracemalloc
from datetime import UTC, datetime, timedelta

from sqlalchemy import insert

from pyexchangeserver.store import (
    Folder,
    Item,
    Recipient,
    RecipientType,
    SpecialFolder,
    session_scope,
)
from pyexchangeserver.store.service import folder_by_role
from pyexchangeserver.web.apps.mail import model

SIZE = 50_000
PAGE_BUDGET_SECONDS = 0.2


def _fill(harness, mail, folder_id: int) -> None:  # noqa: ANN001
    start = datetime(2026, 1, 1, tzinfo=UTC)
    items = [
        {
            "mailbox_id": mail.mailbox_id,
            "folder_id": folder_id,
            "mid": 100_000 + n,
            "message_class": "IPM.Note",
            "added_to_folder_cn": 1,
            "change_number": 1,
            "subject": f"Bulk message {n}",
            "is_read": n % 3 == 0,
            "size": 100,
            "date_received": start + timedelta(seconds=n),
            "body_preview": f"preview of bulk message {n}",
            "conversation_id": f"conv{n // 4:08x}",
        }
        for n in range(SIZE)
    ]
    with session_scope(harness.factory) as session:
        session.execute(insert(Item), items)
        ids = session.scalars(
            Item.__table__.select().with_only_columns(Item.id).where(Item.folder_id == folder_id)
        ).all()
        session.execute(
            insert(Recipient),
            [
                {
                    "item_id": item_id,
                    "recipient_type": RecipientType.ORIG,
                    "email_address": "bulk@example.net",
                    "display_name": "Bulk Sender",
                }
                for item_id in ids
            ],
        )


async def test_a_50000_message_folder_pages_fast_with_flat_memory(mail_web) -> None:
    harness, mail = mail_web
    with session_scope(harness.factory) as session:
        inbox = folder_by_role(session, mail.mailbox_id, SpecialFolder.INBOX)
        assert inbox is not None
        inbox_id, inbox_fid = inbox.id, inbox.fid
        assert isinstance(inbox, Folder)
    _fill(harness, mail, inbox_id)

    start = datetime(2026, 1, 1, tzinfo=UTC)

    def cursor_for_page(number: int) -> model.Cursor | None:
        """The cursor that opens page ``number``: after the last row of the page before it."""
        if number == 0:
            return None
        last_n = SIZE - 1 - (number * model.PAGE_SIZE - 1)
        return model.Cursor(start + timedelta(seconds=last_n), 100_000 + last_n)

    timings: list[float] = []
    peaks: list[int] = []
    with session_scope(harness.factory) as session:
        scope = model.folder_scope(session, mail.mailbox_id, str(inbox_fid))
        assert scope is not None
        for number in (0, 1, 100, 500, 999):  # the first page, the second, and deep ones
            cursor = cursor_for_page(number)
            best = float("inf")
            for _attempt in range(3):  # the box is shared: the best of three is the page's cost
                started = time.perf_counter()
                page = model.list_messages(
                    session, mail.mailbox_id, scope, after=cursor, limit=model.PAGE_SIZE
                )
                best = min(best, time.perf_counter() - started)
            timings.append(best)
            expected_first = SIZE - 1 - number * model.PAGE_SIZE
            assert page.messages[0].subject == f"Bulk message {expected_first}"
            assert len(page.messages) == model.PAGE_SIZE
            tracemalloc.start()
            try:
                model.list_messages(
                    session, mail.mailbox_id, scope, after=cursor, limit=model.PAGE_SIZE
                )
                peaks.append(tracemalloc.get_traced_memory()[1])
            finally:
                tracemalloc.stop()
    assert max(timings) < PAGE_BUDGET_SECONDS, f"page timings {timings}"
    assert max(peaks) < 4 * 1024 * 1024, f"page memory peaks {peaks}"
    assert max(peaks) < 3 * min(peaks), f"memory is not flat across pages: {peaks}"


async def test_the_threaded_list_of_a_big_folder_stays_within_a_page_budget(mail_web) -> None:
    harness, mail = mail_web
    with session_scope(harness.factory) as session:
        inbox = folder_by_role(session, mail.mailbox_id, SpecialFolder.INBOX)
        assert inbox is not None
        inbox_id, inbox_fid = inbox.id, inbox.fid
    _fill(harness, mail, inbox_id)
    with session_scope(harness.factory) as session:
        scope = model.folder_scope(session, mail.mailbox_id, str(inbox_fid))
        assert scope is not None
        started = time.perf_counter()
        page = model.list_messages(
            session, mail.mailbox_id, scope, limit=model.PAGE_SIZE, threaded=True
        )
        elapsed = time.perf_counter() - started
    assert len(page.messages) == model.PAGE_SIZE and page.total == SIZE
    assert all(m.count >= 1 for m in page.messages)
    assert elapsed < 3.0, f"threaded first page took {elapsed:.3f}s"  # ~0.5 s idle; box is shared
