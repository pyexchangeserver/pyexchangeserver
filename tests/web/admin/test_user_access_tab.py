"""The Access tab of a user (devices, sync, web sign-ins, two-step). Hostile first."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from pyexchangeserver.store import Device, WebSession, session_scope
from pyexchangeserver.store.models import AdminAudit, Mailbox, WebTotp

from ..harness import WebFactory, add_totp
from ..helpers import assert_clean_markup
from .support import Admin, audit_rows, deliver_mail, make_ready_admin, post

VICTIM = "victim@example.invalid"
OTHER = "other@example.invalid"
SECRET_SUBJECT = "Confidential merger plans"


def _device(admin: Admin, user_id: int, device_id: str, kind: str = "iPhone") -> int:
    with session_scope(admin.harness.factory) as s:
        row = Device(user_id=user_id, device_id=device_id, device_type=kind)
        s.add(row)
        s.flush()
        return row.id


def _devices(admin: Admin) -> list[str]:
    with session_scope(admin.harness.factory) as s:
        return sorted(s.scalars(select(Device.device_id)))


async def _post(admin: Admin, path: str, **data: str):  # noqa: ANN202
    token = await admin.harness.csrf_token(admin.browser)
    return await post(admin.browser, path, data, token=token)


async def test_a_non_admin_gets_404_on_every_route_of_the_tab(make_web: WebFactory) -> None:
    harness = await make_web()
    assert harness.user is not None
    alice = harness.browser(harness.user)
    uid = harness.user.user_id
    assert (await alice.get(f"/admin/users/{uid}/access")).status == 404
    token = await harness.csrf_token(alice)
    for tail in ("devices/remove", "reset-sync", "sessions/revoke", "two-step/reset"):
        assert (
            await post(alice, f"/admin/users/{uid}/access/{tail}", {}, token=token)
        ).status == 404


async def test_every_action_needs_the_step_up_and_changes_nothing_without_it(
    make_web: WebFactory,
) -> None:
    admin = await make_ready_admin(make_web, sudo=False)
    victim = admin.harness.add_user(VICTIM)
    row = _device(admin, victim.user_id, "d1")
    add_totp(admin.harness.factory, victim)
    base = f"/admin/users/{victim.user_id}/access"
    for tail, data in (
        ("devices/remove", {"device": str(row)}),
        ("reset-sync", {}),
        ("sessions/revoke", {}),
        ("two-step/reset", {}),
    ):
        response = await _post(admin, f"{base}/{tail}", **data)
        assert response.status == 303 and "/admin/confirm" in response.headers["Location"]
    assert _devices(admin) == ["d1"] and not audit_rows(admin.harness)
    with session_scope(admin.harness.factory) as s:
        assert s.get(WebTotp, victim.user_id) is not None


async def test_a_post_without_the_csrf_token_is_refused(make_web: WebFactory) -> None:
    admin = await make_ready_admin(make_web)
    victim = admin.harness.add_user(VICTIM)
    _device(admin, victim.user_id, "d1")
    response = await admin.browser.post(
        f"/admin/users/{victim.user_id}/access/reset-sync", data={}, allow_redirects=False
    )
    assert response.status in (400, 403) and not audit_rows(admin.harness)


async def test_a_device_of_another_account_cannot_be_removed_through_this_one(
    make_web: WebFactory,
) -> None:
    admin = await make_ready_admin(make_web)
    victim = admin.harness.add_user(VICTIM)
    other = admin.harness.add_user(OTHER)
    _device(admin, victim.user_id, "mine")
    foreign = _device(admin, other.user_id, "theirs")
    response = await _post(
        admin, f"/admin/users/{victim.user_id}/access/devices/remove", device=str(foreign)
    )
    assert response.status == 422 and _devices(admin) == ["mine", "theirs"]
    for junk in ("", "x", "-1", "1; DROP", "9" * 40, "１２"):
        bad = await _post(
            admin, f"/admin/users/{victim.user_id}/access/devices/remove", device=junk
        )
        assert bad.status == 422
    assert not audit_rows(admin.harness)


async def test_a_device_is_removed_and_audited_and_the_list_shows_type_and_last_seen(
    make_web: WebFactory,
) -> None:
    admin = await make_ready_admin(make_web)
    victim = admin.harness.add_user(VICTIM)
    keep = _device(admin, victim.user_id, "keep", "Mac")
    gone = _device(admin, victim.user_id, "gone", "<script>alert(1)</script>")
    page = await (await admin.browser.get(f"/admin/users/{victim.user_id}/access")).text()
    assert_clean_markup(page)
    assert "<script>alert(1)" not in page and "&lt;script&gt;" in page
    assert "Mac" in page and "Last seen" in page
    done = await _post(
        admin, f"/admin/users/{victim.user_id}/access/devices/remove", device=str(gone)
    )
    assert done.status == 303 and _devices(admin) == ["keep"]
    assert [r.action for r in audit_rows(admin.harness)] == ["device-remove"]
    assert keep


async def test_reset_sync_rolls_the_epoch_and_says_what_they_will_notice(
    make_web: WebFactory,
) -> None:
    admin = await make_ready_admin(make_web)
    victim = admin.harness.add_user(VICTIM)

    def epoch() -> str:
        with session_scope(admin.harness.factory) as s:
            return s.scalars(
                select(Mailbox.sync_epoch).where(Mailbox.id == victim.mailbox_id)
            ).one()

    before = epoch()
    page = await (await admin.browser.get(f"/admin/users/{victim.user_id}/access")).text()
    assert "downloads the mailbox again" in page
    done = await _post(admin, f"/admin/users/{victim.user_id}/access/reset-sync")
    assert done.status == 303 and epoch() != before
    assert [r.action for r in audit_rows(admin.harness)] == ["sync-reset"]


async def test_sessions_are_revoked_and_two_step_is_reset_for_another_account(
    make_web: WebFactory,
) -> None:
    admin = await make_ready_admin(make_web)
    victim = admin.harness.add_user(VICTIM)
    add_totp(admin.harness.factory, victim)
    admin.harness.browser(victim)
    base = f"/admin/users/{victim.user_id}/access"
    assert (await _post(admin, f"{base}/sessions/revoke")).status == 303
    with session_scope(admin.harness.factory) as s:
        assert not list(s.scalars(select(WebSession).where(WebSession.user_id == victim.user_id)))
        assert s.get(WebTotp, victim.user_id) is not None
    assert (await _post(admin, f"{base}/two-step/reset")).status == 303
    with session_scope(admin.harness.factory) as s:
        assert s.get(WebTotp, victim.user_id) is None
    assert [r.action for r in audit_rows(admin.harness)] == [
        "web-sessions-revoke",
        "web-totp-reset",
    ]


async def test_an_admin_cannot_sign_out_or_reset_the_two_step_of_themselves(
    make_web: WebFactory,
) -> None:
    admin = await make_ready_admin(make_web)
    me = admin.user.user_id
    page = await (await admin.browser.get(f"/admin/users/{me}/access")).text()
    assert "This is you" in page and "Sign out everywhere" not in page
    for tail in ("sessions/revoke", "two-step/reset"):
        assert (await _post(admin, f"/admin/users/{me}/access/{tail}")).status == 422
    with session_scope(admin.harness.factory) as s:
        assert s.get(WebTotp, me) is not None
    assert not audit_rows(admin.harness)


async def test_the_tab_shows_counts_never_mail_and_an_unknown_account_is_404(
    make_web: WebFactory,
) -> None:
    admin = await make_ready_admin(make_web)
    victim = admin.harness.add_user(VICTIM)
    deliver_mail(admin.harness, VICTIM, SECRET_SUBJECT)
    for path in (f"/admin/users/{victim.user_id}/access", f"/admin/users/{victim.user_id}"):
        text = await (await admin.browser.get(path)).text()
        assert SECRET_SUBJECT not in text and "the body of" not in text
    assert (await admin.browser.get("/admin/users/99999/access")).status == 404
    assert (await admin.browser.get("/admin/users/abc/access")).status == 404
    assert (await _post(admin, "/admin/users/99999/access/reset-sync")).status == 404


@pytest.mark.parametrize("tail", ["sessions/revoke", "two-step/reset"])
async def test_the_audit_rows_of_the_tab_carry_no_secret(make_web: WebFactory, tail: str) -> None:
    admin = await make_ready_admin(make_web)
    victim = admin.harness.add_user(VICTIM)
    totp = add_totp(admin.harness.factory, victim)
    await _post(admin, f"/admin/users/{victim.user_id}/access/{tail}")
    with session_scope(admin.harness.factory) as s:
        blob = " ".join(f"{r.detail} {r.target}" for r in s.scalars(select(AdminAudit)))
    assert totp.secret not in blob
