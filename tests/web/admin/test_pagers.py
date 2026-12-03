"""The "Page N of M" line of the Users, Audit log and Mail queue lists, with more rows
than one page. The browser pass found the Audit log answering 500 once it had more than a page of
rows: ``span("text")`` is htpy's id/class shorthand, not a text child."""

from __future__ import annotations

from zoneinfo import ZoneInfo

from pyexchangeserver.adminops.queue import QueuePage
from pyexchangeserver.web.apps.admin import auditlog_views, queue_views, users_views


def test_the_audit_log_pager_renders_with_more_than_one_page() -> None:
    html = str(
        auditlog_views.audit_content(
            rows=[],
            total=120,
            actions=[],
            values={},
            page=2,
            per_page=50,
            zone=ZoneInfo("UTC"),
            clock="12h",
        )
    )
    assert "Page 2 of 3" in html and "Newer" in html and "Older" in html


def test_the_users_pager_renders_with_more_than_one_page() -> None:
    html = str(
        users_views.users_content(
            rows=[], total=120, q="", state="all", kind="all", page=2, per_page=50
        )
    )
    assert "Page 2 of 3" in html


def test_the_queue_pager_renders_with_more_than_one_page() -> None:
    html = str(
        queue_views.queue_content(
            state="waiting",
            page=QueuePage(rows=(), total=120, counts={}),
            number=2,
            per_page=50,
            csrf_token="t",
            zone=ZoneInfo("UTC"),
            clock="12h",
        )
    )
    assert "Page 2 of 3" in html
