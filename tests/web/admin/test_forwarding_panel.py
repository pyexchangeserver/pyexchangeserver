"""The Forwarding panel (docs/rules-editor.md: T5, T18): the list shows user, kind, destinations
and date and never a message; the per-domain switch is a sensitive action, audited."""

from __future__ import annotations

import json

from sqlalchemy import select

from pyexchangeserver.store import InboxRule, session_scope
from pyexchangeserver.store.models import MailDomain

from ..harness import WebFactory
from ..helpers import assert_clean_markup
from .support import Admin, audit_rows, make_ready_admin, post


def add_rule(admin: Admin, actions: list[dict[str, object]], *, enabled: bool = True) -> None:
    with session_scope(admin.harness.factory) as session:
        session.add(
            InboxRule(
                mailbox_id=admin.user.mailbox_id,
                rule_id="a" * 32,
                display_name="<b>Away</b>",
                is_enabled=enabled,
                actions_json=json.dumps(actions),
            )
        )


def switch(admin: Admin) -> bool:
    with session_scope(admin.harness.factory) as session:
        row = session.scalar(select(MailDomain))
        assert row is not None
        return bool(row.allow_outside_forwarding)


def domain_id(admin: Admin) -> int:
    with session_scope(admin.harness.factory) as session:
        row = session.scalar(select(MailDomain))
        assert row is not None
        return row.id


async def test_a_non_admin_gets_404(make_web: WebFactory) -> None:
    harness = await make_web()
    assert harness.user is not None
    alice = harness.browser(harness.user)
    token = await harness.csrf_token(alice)
    assert (await alice.get("/admin/forwarding")).status == 404
    assert (await post(alice, "/admin/forwarding/1", {"allow": "0"}, token=token)).status == 404


async def test_lists_sending_rules_on_or_off_and_escapes(make_web: WebFactory) -> None:
    admin = await make_ready_admin(make_web)
    add_rule(admin, [{"forward": ["away@example.net"]}, {"markRead": True}])
    page = await (await admin.browser.get("/admin/forwarding")).text()
    assert_clean_markup(page)
    assert "away@example.net" in page and "&lt;b&gt;Away" in page and "<b>Away" not in page
    assert admin.user.address in page and "Forward" in page
    with session_scope(admin.harness.factory) as session:
        session.query(InboxRule).delete()
    add_rule(admin, [{"forward": ["away@example.net"]}], enabled=False)
    off = await (await admin.browser.get("/admin/forwarding")).text()
    assert "away@example.net" in off and "Off" in off  # a rule that is off is listed, as off


async def test_switch_is_sensitive_and_audited(make_web: WebFactory) -> None:
    admin = await make_ready_admin(make_web, sudo=False)
    token = await admin.harness.csrf_token(admin.browser)
    first = await post(
        admin.browser, f"/admin/forwarding/{domain_id(admin)}", {"allow": "0"}, token=token
    )
    assert first.status == 303 and first.headers["Location"].startswith("/admin/confirm")
    assert switch(admin) is True
    ready = await make_ready_admin(make_web)
    token = await ready.harness.csrf_token(ready.browser)
    done = await post(
        ready.browser, f"/admin/forwarding/{domain_id(ready)}", {"allow": "0"}, token=token
    )
    assert done.status == 303 and "notice=forwarding-saved" in done.headers["Location"]
    assert switch(ready) is False
    assert [r.action for r in audit_rows(ready.harness)] == ["forwarding-outside-off"]
    back = await post(
        ready.browser, f"/admin/forwarding/{domain_id(ready)}", {"allow": "1"}, token=token
    )
    assert back.status == 303 and switch(ready) is True
    missing = await post(ready.browser, "/admin/forwarding/99999", {"allow": "0"}, token=token)
    assert missing.status == 404


async def test_lists_a_rule_that_waits_for_its_owner_and_one_that_is_off_with_their_state(
    make_web: WebFactory,
) -> None:
    admin = await make_ready_admin(make_web)
    with session_scope(admin.harness.factory) as session:
        for n, awaiting in enumerate((True, False)):
            session.add(
                InboxRule(
                    mailbox_id=admin.user.mailbox_id,
                    rule_id=f"{n}" * 32,
                    display_name=f"rule{n}",
                    is_enabled=False,
                    awaiting_confirmation=awaiting,
                    actions_json=json.dumps([{"forward": [f"out{n}@example.net"]}]),
                )
            )
    page = await (await admin.browser.get("/admin/forwarding")).text()
    assert "out0@example.net" in page and "out1@example.net" in page
    assert "waiting for the owner" in page
