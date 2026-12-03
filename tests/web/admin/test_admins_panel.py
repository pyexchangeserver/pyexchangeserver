"""The Admins panel. Hostile first."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from pyexchangeserver.store import Item, Mailbox, User, create_user, session_scope

from ..harness import WebFactory, add_totp
from .support import Admin, make_ready_admin, post, user_row
from .support import audit_rows as _all_rows


def _eligible(admin: Admin, address: str = "eve@example.invalid") -> int:
    user = admin.harness.add_user(address)
    add_totp(admin.harness.factory, user)
    return user.user_id


def _room(
    admin: Admin, address: str = "room@example.invalid", alias: str = "r@example.invalid"
) -> int:
    with session_scope(admin.harness.factory) as session:
        room = create_user(session, address, "pw", mailbox_type="Room")
        session.flush()
        from pyexchangeserver.store import add_alias
        from pyexchangeserver.store.models import WebTotp

        add_alias(session, room, alias)
        session.add(WebTotp(user_id=room.id, secret="s"))
        session.flush()
        return room.id


def audit_rows(harness):  # noqa: ANN001, ANN201
    """The rows the panel's actions wrote (not the CLI-made grant that set the test admin up)."""
    return [r for r in _all_rows(harness, setup=True) if r.actor != "cli"]


def _is_admin(admin: Admin, address: str) -> bool:
    row = user_row(admin.harness, address)
    assert row is not None
    return row.is_admin


async def _go(admin: Admin, action: str, **data: str):  # noqa: ANN202
    token = await admin.harness.csrf_token(admin.browser)
    return await post(admin.browser, f"/admin/admins/{action}", data, token=token)


@pytest.mark.parametrize("action", ["grant", "revoke", "transfer"])
async def test_without_the_step_up_nothing_changes(make_web: WebFactory, action: str) -> None:
    admin = await make_ready_admin(make_web, sudo=False)
    target = _eligible(admin)
    response = await _go(admin, action, user_id=str(target))
    assert response.status == 303 and response.headers["Location"].startswith("/admin/confirm")
    assert not _is_admin(admin, "eve@example.invalid") and _is_admin(admin, admin.user.address)
    assert not audit_rows(admin.harness)


async def test_a_non_admin_gets_the_404_everywhere(make_web: WebFactory) -> None:
    admin = await make_ready_admin(make_web)
    target = _eligible(admin)
    bob = admin.harness.add_user("bob@example.invalid")
    browser = admin.harness.browser(bob)
    token = await admin.harness.csrf_token(browser)
    assert (await browser.get("/admin/admins")).status == 404
    for action in ("grant", "revoke", "transfer"):
        assert (
            await post(browser, f"/admin/admins/{action}", {"user_id": str(target)}, token=token)
        ).status == 404
    assert not _is_admin(admin, "eve@example.invalid")


async def test_the_picker_lists_only_real_accounts_that_can_sign_in_with_two_step(
    make_web: WebFactory,
) -> None:
    admin = await make_ready_admin(make_web)
    _eligible(admin, "eve@example.invalid")
    _room(admin)
    admin.harness.add_user("nostep@example.invalid")  # no two-step
    off = admin.harness.add_user("off@example.invalid", active=False)
    add_totp(admin.harness.factory, off)
    text = await (await admin.browser.get("/admin/admins")).text()
    assert "eve@example.invalid" in text
    for hidden in ("room@example.invalid", "r@example.invalid", "nostep@", "off@example"):
        assert '<option value="' in text and hidden not in text.split("Make someone an admin")[1]
    assert 'name="address"' not in text  # never a free address field


async def test_a_grant_makes_the_admin_audits_once_and_tells_the_admins(
    make_web: WebFactory,
) -> None:
    admin = await make_ready_admin(make_web)
    target = _eligible(admin)
    response = await _go(admin, "grant", user_id=str(target))
    assert response.status == 303 and response.headers["Location"].endswith("?notice=granted")
    assert _is_admin(admin, "eve@example.invalid")
    rows = audit_rows(admin.harness)
    assert [(r.action, r.target) for r in rows] == [("admin-grant", "eve@example.invalid")]
    assert rows[0].actor == admin.user.address
    with session_scope(admin.harness.factory) as session:
        box = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == admin.user.user_id))
        assert box is not None
        subjects = [
            i.subject for i in session.scalars(select(Item).where(Item.mailbox_id == box.id))
        ]
    assert any("Admin granted" in s for s in subjects)
    # granting again changes nothing and writes no second row
    again = await _go(admin, "grant", user_id=str(target))
    assert again.status in (303, 422) and len(audit_rows(admin.harness)) == 1


@pytest.mark.parametrize(
    "junk",
    [
        "",
        "abc",
        "-1",
        "1e3",
        "0",
        "99999999",
        "1 OR 1=1",
        "1;DROP TABLE user",
        "０１",
        "2" * 40,
        "room@example.invalid",
    ],
)
async def test_a_value_that_is_not_a_picked_account_grants_nothing(
    make_web: WebFactory, junk: str
) -> None:
    admin = await make_ready_admin(make_web)
    _eligible(admin)
    before = len([1 for _ in audit_rows(admin.harness)])
    response = await _go(admin, "grant", user_id=junk)
    assert response.status == 422
    assert len(audit_rows(admin.harness)) == before
    with session_scope(admin.harness.factory) as session:
        assert session.scalars(select(User.id).where(User.is_admin.is_(True))).all() == [
            admin.user.user_id
        ]


async def test_a_free_address_field_is_ignored_and_an_alias_of_a_room_cannot_be_granted(
    make_web: WebFactory,
) -> None:
    admin = await make_ready_admin(make_web)
    room = _room(admin)
    free = await _go(admin, "grant", address="eve@example.invalid", alias="r@example.invalid")
    assert free.status == 422
    by_room_id = await _go(admin, "grant", user_id=str(room))
    assert by_room_id.status == 422 and "not a user mailbox" in await by_room_id.text()
    by_alias = await _go(admin, "grant", user_id="r@example.invalid")
    assert by_alias.status == 422
    with session_scope(admin.harness.factory) as session:
        assert session.scalars(select(User.id).where(User.is_admin.is_(True))).all() == [
            admin.user.user_id
        ]
    assert not audit_rows(admin.harness)


async def test_an_account_without_two_step_or_disabled_cannot_be_granted(
    make_web: WebFactory,
) -> None:
    admin = await make_ready_admin(make_web)
    nostep = admin.harness.add_user("nostep@example.invalid").user_id
    off = admin.harness.add_user("off@example.invalid", active=False)
    add_totp(admin.harness.factory, off)
    for target in (nostep, off.user_id):
        response = await _go(admin, "grant", user_id=str(target))
        assert response.status == 422
    assert not audit_rows(admin.harness)


async def test_revoke_takes_the_role_and_the_last_admin_is_refused(make_web: WebFactory) -> None:
    admin = await make_ready_admin(make_web)
    last = await _go(admin, "revoke", user_id=str(admin.user.user_id))
    assert last.status == 422 and "last active admin" in await last.text()
    assert _is_admin(admin, admin.user.address)
    target = _eligible(admin)
    await _go(admin, "grant", user_id=str(target))
    revoked = await _go(admin, "revoke", user_id=str(target))
    assert revoked.status == 303 and not _is_admin(admin, "eve@example.invalid")
    assert [r.action for r in audit_rows(admin.harness)] == ["admin-grant", "admin-revoke"]
    not_admin = await _go(admin, "revoke", user_id=str(target))
    assert not_admin.status == 422


async def test_revoking_oneself_ends_the_admin_at_once(make_web: WebFactory) -> None:
    admin = await make_ready_admin(make_web)
    await _go(admin, "grant", user_id=str(_eligible(admin)))
    response = await _go(admin, "revoke", user_id=str(admin.user.user_id))
    assert response.status == 303
    assert (await admin.browser.get("/admin/admins")).status == 404


async def test_a_transfer_hands_the_role_over_and_the_sender_is_out(make_web: WebFactory) -> None:
    admin = await make_ready_admin(make_web)
    nostep = admin.harness.add_user("nostep@example.invalid").user_id
    assert (await _go(admin, "transfer", user_id=str(nostep))).status == 422
    assert (await _go(admin, "transfer", user_id=str(admin.user.user_id))).status == 422
    assert _is_admin(admin, admin.user.address)
    target = _eligible(admin)
    response = await _go(admin, "transfer", user_id=str(target))
    assert response.status == 303
    assert _is_admin(admin, "eve@example.invalid") and not _is_admin(admin, admin.user.address)
    assert (await admin.browser.get("/admin/admins")).status == 404
    actions = [r.action for r in audit_rows(admin.harness)]
    assert actions == ["admin-grant", "admin-revoke"]


async def test_markup_in_a_name_is_escaped_on_the_page(make_web: WebFactory) -> None:
    admin = await make_ready_admin(make_web)
    target = _eligible(admin)
    with session_scope(admin.harness.factory) as session:
        row = session.get(User, target)
        assert row is not None
        row.display_name = "<script>alert(1)</script>"
    text = await (await admin.browser.get("/admin/admins")).text()
    assert "<script>alert(1)" not in text and "&lt;script&gt;alert(1)" in text
