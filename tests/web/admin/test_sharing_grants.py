"""The panel cannot hand an admin a way into a mailbox, and the owner is told."""

from __future__ import annotations

from sqlalchemy import select

from pyexchangeserver.adminops import sharing
from pyexchangeserver.adminops.audit import CLI
from pyexchangeserver.store import (
    DelegateGrant,
    Item,
    User,
    session_scope,
)

from .support import Admin, make_ready_admin, post

OWNER = "owner@example.invalid"
FRIEND = "friend@example.invalid"
BASE = "/admin/users/{}/sharing"


async def _post(admin: Admin, path: str, **data: str):  # noqa: ANN202
    token = await admin.harness.csrf_token(admin.browser)
    return await post(admin.browser, path, data, token=token)


def _grants(admin: Admin) -> list[DelegateGrant]:
    with session_scope(admin.harness.factory) as s:
        rows = list(s.scalars(select(DelegateGrant)))
        s.expunge_all()
        return rows


def _inbox(admin: Admin, user_id: int) -> list[str]:
    with session_scope(admin.harness.factory) as s:
        row = s.get(User, user_id)
        assert row is not None and row.mailbox is not None
        return [
            str(i.subject) for i in s.scalars(select(Item).where(Item.mailbox_id == row.mailbox.id))
        ]


async def test_the_panel_does_not_offer_impersonate(make_web) -> None:
    admin = await make_ready_admin(make_web)
    owner = admin.harness.add_user(OWNER)
    page = await (await admin.browser.get(BASE.format(owner.user_id))).text()
    assert 'name="impersonate"' not in page and "no trace of who did it" not in page


async def test_an_admin_cannot_grant_itself_a_delegate_or_a_folder_permission(make_web) -> None:
    admin = await make_ready_admin(make_web)
    owner = admin.harness.add_user(OWNER)
    base = BASE.format(owner.user_id)
    r = await _post(
        admin,
        f"{base}/delegates",
        grantee=str(admin.user.user_id),
        impersonate="1",
        view_private="1",
    )
    assert r.status == 422 and not _grants(admin)
    for who in (admin.user.address, admin.user.address.upper()):
        r = await _post(admin, f"{base}/permissions", folder="inbox", grantee=who, role="Reviewer")
        assert r.status == 422
    assert not _inbox(admin, owner.user_id)  # no notice for a refused grant


async def test_a_form_field_called_impersonate_changes_nothing(make_web) -> None:
    admin = await make_ready_admin(make_web)
    owner = admin.harness.add_user(OWNER)
    friend = admin.harness.add_user(FRIEND)
    r = await _post(
        admin,
        f"{BASE.format(owner.user_id)}/delegates",
        grantee=str(friend.user_id),
        impersonate="on",
    )
    assert r.status == 303
    assert [g.can_impersonate for g in _grants(admin)] == [False]


async def test_a_grant_from_the_command_line_keeps_its_impersonate_when_the_panel_saves(
    make_web,
) -> None:
    admin = await make_ready_admin(make_web)
    owner = admin.harness.add_user(OWNER)
    friend = admin.harness.add_user(FRIEND)
    with session_scope(admin.harness.factory) as s:
        sharing.add_delegate(
            s,
            s.get_one(User, owner.user_id),
            s.get_one(User, friend.user_id),
            can_impersonate=True,
            actor=CLI,
        )
    r = await _post(
        admin,
        f"{BASE.format(owner.user_id)}/delegates",
        grantee=str(friend.user_id),
        view_private="on",
    )
    assert r.status == 303
    [grant] = _grants(admin)
    assert grant.can_impersonate and grant.view_private_items


async def test_the_owner_is_told_of_every_grant_naming_the_admin(make_web) -> None:
    admin = await make_ready_admin(make_web)
    owner = admin.harness.add_user(OWNER)
    friend = admin.harness.add_user(FRIEND)
    base = BASE.format(owner.user_id)
    assert (await _post(admin, f"{base}/delegates", grantee=str(friend.user_id))).status == 303
    r = await _post(admin, f"{base}/permissions", folder="inbox", grantee=FRIEND, role="Reviewer")
    assert r.status == 303
    subjects = _inbox(admin, owner.user_id)
    assert len(subjects) == 2 and all("administrator" in s for s in subjects)
    with session_scope(admin.harness.factory) as s:
        row = s.get(User, owner.user_id)
        assert row is not None and row.mailbox is not None
        blobs = [
            bytes(i.mime_blob or b"")
            for i in s.scalars(select(Item).where(Item.mailbox_id == row.mailbox.id))
        ]
    assert all(admin.user.address.encode() in b for b in blobs)
    assert any(FRIEND.encode() in b for b in blobs)
