"""Reset password, disable, enable, delete in the Users panel. Hostile first."""

from __future__ import annotations

import json

import pytest
from sqlalchemy import select

from pyexchangeserver import security
from pyexchangeserver.store import Item, User, session_scope
from pyexchangeserver.store.models import AdminAudit

from ..harness import WebFactory
from ..helpers import assert_clean_markup
from .support import (
    Admin,
    audit_rows,
    deliver_mail,
    finish_job,
    make_ready_admin,
    post,
    session_id,
    user_row,
)

NEW = "tidy-walrus-ladder-41"
VICTIM = "victim@example.invalid"


async def _victim(admin: Admin, *, active: bool = True) -> int:
    return admin.harness.add_user(VICTIM, active=active).user_id


async def _act(admin: Admin, user_id: int, action: str, **data: str):  # noqa: ANN202
    token = await admin.harness.csrf_token(admin.browser)
    return await post(admin.browser, f"/admin/users/{user_id}/{action}", data, token=token)


def _state(admin: Admin, address: str = VICTIM) -> User:
    row = user_row(admin.harness, address)
    assert row is not None
    return row


# ---- without the step-up nothing changes ------------------------------------------------------


@pytest.mark.parametrize(
    ("action", "data"),
    [
        ("password", {"new_password": NEW}),
        ("disable", {}),
        ("enable", {}),
        ("delete", {"confirm_address": VICTIM}),
    ],
)
async def test_a_session_without_the_step_up_is_sent_to_confirm_and_nothing_changes(
    make_web: WebFactory, action: str, data: dict[str, str]
) -> None:
    admin = await make_ready_admin(make_web, sudo=False)
    victim = await _victim(admin, active=action != "enable")
    before = _state(admin)
    response = await _act(admin, victim, action, **data)
    assert response.status == 303
    assert response.headers["Location"].startswith("/admin/confirm?next=")
    after = _state(admin)
    assert (after.password_hash, after.is_active) == (before.password_hash, before.is_active)
    assert not audit_rows(admin.harness)


# ---- reset -------------------------------------------------------------------------------------


async def test_a_reset_sets_the_password_ends_their_sessions_and_leaves_no_trace_of_it(
    make_web: WebFactory, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("DEBUG")
    admin = await make_ready_admin(make_web)
    victim = admin.harness.add_user(VICTIM)
    theirs = admin.harness.browser(victim)
    assert (await theirs.get("/settings")).status == 200
    response = await _act(admin, victim.user_id, "password", new_password=NEW)
    assert response.status == 303 and response.headers["Location"].endswith("?notice=password")
    assert security.verify_password(_state(admin).password_hash, NEW)
    answer = await theirs.get("/settings", allow_redirects=False)
    assert answer.status == 303 and answer.headers["Location"].startswith("/signin")
    rows = [r for r in audit_rows(admin.harness) if r.action == "user-password-reset"]
    assert len(rows) == 1 and rows[0].target == VICTIM and rows[0].actor == admin.user.address
    with session_scope(admin.harness.factory) as session:
        dump = json.dumps(
            [[r.detail, r.target, r.actor] for r in session.scalars(select(AdminAudit))]
        )
        assert NEW not in dump
        mails = [
            (i.subject, i.mime_blob)
            for i in session.scalars(select(Item).where(Item.mailbox_id == victim.mailbox_id))
        ]
    assert len(mails) == 1
    subject, stored = mails[0]
    raw = bytes(stored or b"")
    assert "reset" in subject and admin.user.address.encode() in raw
    assert NEW.encode() not in raw and NEW not in caplog.text


async def test_a_weak_or_empty_password_is_refused_and_changes_nothing(
    make_web: WebFactory,
) -> None:
    admin = await make_ready_admin(make_web)
    victim = await _victim(admin)
    before = _state(admin).password_hash
    for weak in ("", "short", "victim-victim-1", "password1234", "x" * 1500):
        response = await _act(admin, victim, "password", new_password=weak)
        assert response.status == 422, weak
    assert _state(admin).password_hash == before and not audit_rows(admin.harness)


async def test_the_generator_on_the_user_page_shows_a_password_and_changes_nothing(
    make_web: WebFactory,
) -> None:
    admin = await make_ready_admin(make_web)
    victim = await _victim(admin)
    before = _state(admin).password_hash
    response = await _act(admin, victim, "password", new_password="", generate="1")
    assert response.status == 200 and "new_password" in await response.text()
    assert _state(admin).password_hash == before and not audit_rows(admin.harness)


async def test_an_admin_cannot_reset_disable_or_delete_themselves(make_web: WebFactory) -> None:
    admin = await make_ready_admin(make_web)
    me = admin.user.user_id
    # a second active admin so that the last-admin rule is not what stops it
    other = admin.harness.add_user("second@example.invalid")
    with session_scope(admin.harness.factory) as session:
        row = session.get(User, other.user_id)
        assert row is not None
        row.is_admin = True
    before = _state(admin, admin.user.address)
    for action, data in (
        ("password", {"new_password": NEW}),
        ("disable", {}),
        ("delete", {"confirm_address": admin.user.address}),
    ):
        response = await _act(admin, me, action, **data)
        assert response.status == 422, action
        assert "your own" in await response.text()
    after = _state(admin, admin.user.address)
    assert (after.password_hash, after.is_active) == (before.password_hash, before.is_active)
    page = await (await admin.browser.get(f"/admin/users/{me}")).text()
    assert "This is you" in page and 'action="/admin/users/' + str(me) + '/delete"' not in page


# ---- disable / enable / delete ----------------------------------------------------------------


async def test_disable_signs_them_out_audits_once_and_enable_restores(make_web: WebFactory) -> None:
    admin = await make_ready_admin(make_web)
    victim = admin.harness.add_user(VICTIM)
    theirs = admin.harness.browser(victim)
    assert (await theirs.get("/settings")).status == 200
    response = await _act(admin, victim.user_id, "disable")
    assert response.status == 303 and response.headers["Location"].endswith("?notice=disabled")
    assert not _state(admin).is_active
    assert (await theirs.get("/settings", allow_redirects=False)).status == 303
    page = await (await admin.browser.get(f"/admin/users/{victim.user_id}")).text()
    assert "Delete the account for good" in page and "Enable the account" in page
    assert [r.action for r in audit_rows(admin.harness)] == ["user-disable"]
    response = await _act(admin, victim.user_id, "enable")
    assert response.status == 303 and _state(admin).is_active
    assert [r.action for r in audit_rows(admin.harness)] == ["user-disable", "user-enable"]
    active_page = await (await admin.browser.get(f"/admin/users/{victim.user_id}")).text()
    assert "Delete the account for good" not in active_page  # only a disabled account offers it


async def test_another_admin_can_be_disabled_then_deleted_while_one_active_admin_remains(
    make_web: WebFactory,
) -> None:
    """Through the web the actor is itself an active admin, so the last-admin guard is the
    adminops test's (it is reached here only by acting on oneself, which is refused first)."""
    admin = await make_ready_admin(make_web)
    second = admin.harness.add_user("second@example.invalid")
    with session_scope(admin.harness.factory) as session:
        row = session.get(User, second.user_id)
        assert row is not None
        row.is_admin = True
    assert (await _act(admin, second.user_id, "disable")).status == 303
    ok = await _act(admin, second.user_id, "delete", confirm_address="second@example.invalid")
    await finish_job(admin, ok)  # the delete runs as a job (c7)
    assert user_row(admin.harness, "second@example.invalid") is None
    assert user_row(admin.harness, admin.user.address) is not None


async def test_deleting_needs_a_disabled_account_and_the_address_typed_exactly(
    make_web: WebFactory,
) -> None:
    admin = await make_ready_admin(make_web)
    victim = await _victim(admin)
    deliver_mail(admin.harness, VICTIM, subject="precious", count=2)
    still_active = await _act(admin, victim, "delete", confirm_address=VICTIM)
    assert still_active.status == 422 and "Disable the account first" in await still_active.text()
    await _act(admin, victim, "disable")
    for typed in ("", "VICTIM@example.invalid", VICTIM + " ", "victim"):
        wrong = await _act(admin, victim, "delete", confirm_address=typed)
        assert wrong.status == 422 and "letter for letter" in await wrong.text(), typed
    assert user_row(admin.harness, VICTIM) is not None
    done = await _act(admin, victim, "delete", confirm_address=VICTIM)
    text = await finish_job(admin, done)  # the delete runs as a job (c7)
    assert "was deleted" in text and "2 item(s)" in text and "Finished" in text
    assert_clean_markup(text)
    assert user_row(admin.harness, VICTIM) is None
    assert [r.action for r in audit_rows(admin.harness)] == [
        "user-disable",
        "job-start",
        "user-delete",
        "job-end",
    ]
    assert (await admin.browser.get(f"/admin/users/{victim}")).status == 404


async def test_a_non_admin_cannot_use_any_of_these(make_web: WebFactory) -> None:
    admin = await make_ready_admin(make_web)
    victim = await _victim(admin)
    bob = admin.harness.add_user("bob@example.invalid")
    browser = admin.harness.browser(bob)
    token = await admin.harness.csrf_token(browser)
    for action in ("password", "disable", "enable", "delete"):
        answer = await post(browser, f"/admin/users/{victim}/{action}", {}, token=token)
        assert answer.status == 404
    assert _state(admin).is_active and session_id(admin.harness, bob)
