"""The Health panel's checks and the monitor's results. Hostile first."""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime, timedelta

from pyexchangeserver.store import OutboundMessage, OutboundState, session_scope

from ..harness import WebFactory, dev_config
from ..helpers import assert_clean_markup
from .fake_helper import FakeHelper
from .support import make_ready_admin

HOSTILE = "<script>alert(1)</script>"


async def test_the_monitors_failing_names_and_a_dead_rspamd_are_escaped(
    make_web: WebFactory, helper: FakeHelper
) -> None:
    helper.absent = False
    helper.monitor_failing = (HOSTILE, "smtp.25")
    helper.monitor_last_run = time.time() - 120
    helper.timers = {"pyx-monitor.timer": {"active": "active", "enabled": "enabled"}}
    helper.services = {"pyexchangeserver": f"active {HOSTILE}"}
    admin = await make_ready_admin(make_web, config=dev_config(rspamd_url="http://127.0.0.1:1"))
    page = await (await admin.browser.get("/admin/health")).text()
    assert HOSTILE not in page and "&lt;script&gt;" in page
    assert "smtp.25" in page and "Needs attention" in page
    assert "rspamd does not answer" in page
    assert_clean_markup(page)


async def test_with_the_helper_absent_the_in_process_checks_still_show(
    make_web: WebFactory,
) -> None:
    admin = await make_ready_admin(make_web)
    page = await (await admin.browser.get("/admin/health")).text()
    for words in ("Outgoing mail", "Database", "Disk space", "Certificate", "Spam filter"):
        assert words in page, words
    assert "helper, which is not running here" in page
    assert "Integrity checks" in page  # the c7 jobs are still there
    assert_clean_markup(page)


async def test_a_stuck_queue_shows_and_the_page_has_no_message_content(
    make_web: WebFactory,
) -> None:
    admin = await make_ready_admin(make_web)
    with session_scope(admin.harness.factory) as session:
        session.add(
            OutboundMessage(
                envelope_from="a@example.invalid",
                envelope_to=json.dumps(["b@example.net"]),
                state=OutboundState.QUEUED,
                created_at=datetime.now(UTC) - timedelta(hours=8),
                mime_blob=b"Subject: Confidential merger\r\n\r\nbody",
            )
        )
    page = await (await admin.browser.get("/admin/health")).text()
    assert "1 waiting" in page and "Needs attention" in page and "Confidential" not in page


async def test_a_healthy_monitor_says_when_it_last_ran(
    make_web: WebFactory, helper: FakeHelper
) -> None:
    helper.absent = False
    helper.monitor_last_run = time.time() - 60
    helper.timers = {"pyx-monitor.timer": {"active": "active", "enabled": "enabled"}}
    admin = await make_ready_admin(make_web)
    page = await (await admin.browser.get("/admin/health")).text()
    assert "Last run" in page and "No check is failing" in page
    helper.timers = {"pyx-monitor.timer": {"active": "inactive", "enabled": "disabled"}}
    assert "monitor is not turned on" in await (await admin.browser.get("/admin/health")).text()
