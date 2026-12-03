"""The Dashboard's health summary, launch checklist and recent activity. Hostile first:
markup in an audit row and in the helper's words."""

from __future__ import annotations

import json
from datetime import UTC, datetime

from lxml import html as lxml_html

from pyexchangeserver.adminops import audit, launch
from pyexchangeserver.store import create_user, session_scope
from pyexchangeserver.store.models import MailDomain, MailProbe

from ..harness import WebFactory, dev_config
from ..helpers import assert_clean_markup
from .fake_helper import FakeHelper
from .support import Admin, make_ready_admin

HOSTILE = "<script>alert(1)</script>"


def items(page: str) -> dict[str, str]:
    """label -> the state badge's words, from the checklist."""
    tree = lxml_html.fromstring(page)
    out = {}
    for li in tree.xpath("//ul[contains(@class,'admin-checklist')]/li"):
        label = li.xpath("string(.//span[@class='admin-check-label'])")
        badge = li.xpath("string(.//span[@class='admin-badge'])")
        out[label] = badge
    return out


async def test_a_hostile_audit_row_is_escaped_on_the_dashboard(make_web: WebFactory) -> None:
    admin = await make_ready_admin(make_web)
    with session_scope(admin.harness.factory) as session:
        audit.record(session, action="user-create", actor=HOSTILE, target=HOSTILE)
    page = await (await admin.browser.get("/admin")).text()
    assert HOSTILE not in page and "&lt;script&gt;" in page
    assert_clean_markup(page)


async def test_with_the_helper_absent_the_checklist_says_what_it_cannot_know(
    make_web: WebFactory,
) -> None:
    admin = await make_ready_admin(make_web)
    page = await (await admin.browser.get("/admin")).text()
    state = items(page)
    assert list(state) == [
        "Publish MX, last",
        "Receive a test message",
        "Send a test message",
        "Create the first users",
        "Turn on backups",
        "Set up alerts",
    ]
    assert state["Turn on backups"] == "Not known" and state["Set up alerts"] == "Not known"
    assert state["Publish MX, last"] == "To do" and "needs the helper" in page
    assert "Getting started" in page and "Health" in page and "Recent activity" in page
    for href in ("/admin/domains", "/admin/users", "/admin/backups", "/admin/health"):
        assert f'href="{href}"' in page, href


async def test_what_is_done_is_ticked_from_the_database_and_the_helper(
    make_web: WebFactory, helper: FakeHelper
) -> None:
    helper.absent = False
    helper.configured = {"s3": True, "ssec_key": True, "ntfy": True, "rspamd_password": False}
    helper.services["litestream"] = "active"
    admin = await make_ready_admin(make_web)
    with session_scope(admin.harness.factory) as session:
        domain = session.query(MailDomain).one()
        domain.checks_json = json.dumps({"ok": 6, "of": 6, "mx": True})
        session.add(
            MailProbe(
                domain_id=domain.id,
                address="probe-x@example.invalid",
                expires_at=datetime.now(UTC),
                received_at=datetime.now(UTC),
            )
        )
        audit.record(session, action=launch.OUTBOUND_TEST_ACTION, actor="admin@example.invalid")
        create_user(session, "bob@example.invalid", "a-long-password-1")
    page = await (await admin.browser.get("/admin")).text()
    assert set(items(page).values()) == {"Done"}, items(page)


def test_launch_facts_read_the_database_only(factory) -> None:  # noqa: ANN001
    with session_scope(factory) as session:
        facts = launch.read_facts(session)
    assert facts == launch.LaunchFacts(0, False, False, False, 0)
    with session_scope(factory) as session:
        session.add(MailDomain(name="example.invalid", checks_json="not json"))
        session.add(
            MailDomain(name="b.invalid", checks_json=json.dumps({"ok": 3, "of": 6, "mx": False}))
        )
    with session_scope(factory) as session:
        facts = launch.read_facts(session)
    assert facts.domains == 2 and not facts.mx_published
    with session_scope(factory) as session:
        session.add(
            MailDomain(name="c.invalid", checks_json=json.dumps({"ok": 6, "of": 6, "mx": True}))
        )
    with session_scope(factory) as session:
        assert launch.read_facts(session).mx_published


async def test_the_health_summary_names_what_is_wrong(
    make_web: WebFactory, helper: FakeHelper
) -> None:
    helper.absent = False
    helper.monitor_failing = ("smtp.25",)
    helper.timers = {"pyx-monitor.timer": {"active": "active", "enabled": "enabled"}}
    helper.monitor_last_run = 1.0
    cfg = dev_config(rspamd_url="http://127.0.0.1:1")
    admin: Admin = await make_ready_admin(make_web, config=cfg)
    page = await (await admin.browser.get("/admin")).text()
    assert "Spam filter" in page and "monitor reports 1 failing" in page
    assert "needs attention" in page.lower()
