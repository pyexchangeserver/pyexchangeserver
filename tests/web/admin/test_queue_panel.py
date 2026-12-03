"""The Mail queue panel. Hostile first: ``<script>`` in a remote error, no message
content on the page, a non-admin gets 404, retry and remove need the step-up."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, text

from pyexchangeserver.store import OutboundMessage, OutboundState, session_scope

from ..harness import WebFactory
from ..helpers import assert_clean_markup
from .support import Admin, audit_rows, make_ready_admin, post

SUBJECT = "Confidential merger plans"
HOSTILE = "550 5.1.1 <script>alert('x')</script> no such user"
BIG = f"Subject: {SUBJECT}\r\n\r\n".encode() + b"y" * 400_000


def add(
    admin: Admin,
    *,
    state: OutboundState = OutboundState.QUEUED,
    due: timedelta | None = timedelta(hours=1),
    mime: bytes = BIG,
    error: str | None = HOSTILE,
) -> int:
    with session_scope(admin.harness.factory) as session:
        row = OutboundMessage(
            envelope_from="alice@example.invalid",
            envelope_to=json.dumps(["bob@example.net"]),
            state=state,
            attempts=3,
            next_attempt_at=None if due is None else datetime.now(UTC) + due,
            last_error=error,
            mime_blob=mime,
        )
        session.add(row)
        session.flush()
        return row.id


def refs(admin: Admin) -> list[int]:
    with session_scope(admin.harness.factory) as session:
        return [
            int(r)
            for (r,) in session.execute(
                text("SELECT refs FROM blob WHERE size > 300000 ORDER BY id")
            )
        ]


def state_of(admin: Admin, rid: int) -> str:
    with session_scope(admin.harness.factory) as session:
        return str(session.scalar(select(OutboundMessage.state).where(OutboundMessage.id == rid)))


async def _post(admin: Admin, path: str, **data: str):  # noqa: ANN202
    token = await admin.harness.csrf_token(admin.browser)
    return await post(admin.browser, path, data, token=token)


async def test_a_non_admin_gets_404(make_web: WebFactory) -> None:
    harness = await make_web()
    assert harness.user is not None
    alice = harness.browser(harness.user)
    token = await harness.csrf_token(alice)
    assert (await alice.get("/admin/queue")).status == 404
    for act in ("retry", "remove"):
        assert (await post(alice, f"/admin/queue/1/{act}", {}, token=token)).status == 404


async def test_the_page_escapes_a_remote_error_and_shows_no_message(make_web: WebFactory) -> None:
    admin = await make_ready_admin(make_web)
    add(admin)
    page = await (await admin.browser.get("/admin/queue")).text()
    assert "<script>alert" not in page and "&lt;script&gt;" in page
    assert_clean_markup(page)
    assert SUBJECT not in page and "bob@example.net" in page
    assert "alice@example.invalid" in page


async def test_retry_and_remove_need_the_step_up(make_web: WebFactory) -> None:
    admin = await make_ready_admin(make_web, sudo=False)
    rid = add(admin)
    for act in ("retry", "remove"):
        response = await _post(admin, f"/admin/queue/{rid}/{act}")
        assert response.status == 303 and response.headers["Location"].startswith("/admin/confirm")
    assert state_of(admin, rid) == "queued" and refs(admin) == [1]
    assert not audit_rows(admin.harness)


async def test_remove_frees_the_stored_copy_and_audits_without_content(
    make_web: WebFactory,
) -> None:
    admin = await make_ready_admin(make_web)
    rid = add(admin)
    response = await _post(admin, f"/admin/queue/{rid}/remove", state="queued")
    assert response.status == 303 and "notice=queue-removed" in response.headers["Location"]
    assert state_of(admin, rid) == "failed" and refs(admin) == [0]
    rows = audit_rows(admin.harness)
    assert [r.action for r in rows] == ["queue-remove"] and rows[0].target == str(rid)
    assert SUBJECT not in repr(vars(rows[0]))
    failed = await (await admin.browser.get("/admin/queue?state=failed")).text()
    assert "Removed by an admin" in failed and "Retry now" not in failed


async def test_a_row_the_relay_holds_is_refused_and_unchanged(make_web: WebFactory) -> None:
    admin = await make_ready_admin(make_web)
    due = add(admin, due=None)
    overdue = add(admin, due=timedelta(minutes=-5))
    page = await (await admin.browser.get("/admin/queue")).text()
    assert "Retry now" not in page and "Remove" not in page.replace("Removed", "")
    for rid in (due, overdue):
        for act in ("retry", "remove"):
            response = await _post(admin, f"/admin/queue/{rid}/{act}")
            assert response.status == 422 and "relay has this" in await response.text()
        assert state_of(admin, rid) == "queued"
    assert refs(admin) == [2]  # both rows share one body, still referred twice
    assert not audit_rows(admin.harness)


async def test_retry_makes_it_due_and_audits(make_web: WebFactory) -> None:
    admin = await make_ready_admin(make_web)
    rid = add(admin)
    response = await _post(admin, f"/admin/queue/{rid}/retry", state="queued")
    assert response.status == 303
    with session_scope(admin.harness.factory) as session:
        row = session.get(OutboundMessage, rid)
        assert row is not None and row.next_attempt_at is not None
        assert row.next_attempt_at.replace(tzinfo=UTC) <= datetime.now(UTC)
    assert [r.action for r in audit_rows(admin.harness)] == ["queue-retry"]


async def test_bad_ids_and_states_are_harmless(make_web: WebFactory) -> None:
    admin = await make_ready_admin(make_web)
    assert (await _post(admin, "/admin/queue/abc/remove")).status == 404
    assert (await _post(admin, "/admin/queue/999/remove")).status == 422
    page = await admin.browser.get("/admin/queue?state=<script>&page=-1")
    assert page.status == 200 and "<script>" not in await page.text()
