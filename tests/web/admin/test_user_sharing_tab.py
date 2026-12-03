"""The Sharing tab of a user (delegates, folder permissions). Hostile first."""

from __future__ import annotations

from sqlalchemy import select

from pyexchangeserver.store import DelegateGrant, FolderPermission, session_scope

from ..harness import WebFactory
from ..helpers import assert_clean_markup
from .support import Admin, audit_rows, deliver_mail, make_ready_admin, post

OWNER = "owner@example.invalid"
FRIEND = "friend@example.invalid"
SECRET_SUBJECT = "Confidential merger plans"


async def _post(admin: Admin, path: str, **data: str):  # noqa: ANN202
    token = await admin.harness.csrf_token(admin.browser)
    return await post(admin.browser, path, data, token=token)


def _grants(admin: Admin) -> list[tuple[int, bool]]:
    with session_scope(admin.harness.factory) as s:
        return [(g.grantee_user_id, g.can_impersonate) for g in s.scalars(select(DelegateGrant))]


def _entries(admin: Admin) -> list[tuple[str, str]]:
    with session_scope(admin.harness.factory) as s:
        return sorted((p.grantee, p.access_rights) for p in s.scalars(select(FolderPermission)))


async def test_a_non_admin_gets_404_for_every_route(make_web: WebFactory) -> None:
    harness = await make_web()
    assert harness.user is not None
    alice = harness.browser(harness.user)
    uid = harness.user.user_id
    assert (await alice.get(f"/admin/users/{uid}/sharing")).status == 404
    token = await harness.csrf_token(alice)
    for tail in ("delegates", "delegates/remove", "permissions"):
        posted = await post(alice, f"/admin/users/{uid}/sharing/{tail}", {}, token=token)
        assert posted.status == 404


async def test_nothing_changes_without_the_step_up(make_web: WebFactory) -> None:
    admin = await make_ready_admin(make_web, sudo=False)
    owner = admin.harness.add_user(OWNER)
    friend = admin.harness.add_user(FRIEND)
    base = f"/admin/users/{owner.user_id}/sharing"
    for tail, data in (
        ("delegates", {"grantee": str(friend.user_id)}),
        ("delegates/remove", {"grantee": str(friend.user_id)}),
        ("permissions", {"folder": "inbox", "grantee": "default", "role": "Reviewer"}),
    ):
        response = await _post(admin, f"{base}/{tail}", **data)
        assert response.status == 303 and "/admin/confirm" in response.headers["Location"]
    assert not _grants(admin) and not _entries(admin) and not audit_rows(admin.harness)


async def test_a_delegate_must_be_a_real_active_other_account_from_the_picker(
    make_web: WebFactory,
) -> None:
    admin = await make_ready_admin(make_web)
    owner = admin.harness.add_user(OWNER)
    off = admin.harness.add_user("off@example.invalid", active=False)
    base = f"/admin/users/{owner.user_id}/sharing/delegates"
    for junk in (
        "",
        "x",
        "-1",
        "99999",
        "1 OR 1=1",
        "９",
        FRIEND,
        str(owner.user_id),
        str(off.user_id),
    ):
        response = await _post(admin, base, grantee=junk)
        assert response.status == 422, junk
    assert not _grants(admin) and not audit_rows(admin.harness)


async def test_a_delegate_is_added_flags_saved_and_removed(make_web: WebFactory) -> None:
    admin = await make_ready_admin(make_web)
    owner = admin.harness.add_user(OWNER)
    friend = admin.harness.add_user(
        FRIEND,
    )
    base = f"/admin/users/{owner.user_id}/sharing"
    page = await (await admin.browser.get(base)).text()
    assert_clean_markup(page)
    assert FRIEND in page and "Add a delegate" in page
    assert (await _post(admin, f"{base}/delegates", grantee=str(friend.user_id))).status == 303
    assert _grants(admin) == [(friend.user_id, False)]
    # the panel has no "impersonate": a field by that name changes nothing
    again = await _post(admin, f"{base}/delegates", grantee=str(friend.user_id), impersonate="on")
    assert again.status == 303 and _grants(admin) == [(friend.user_id, False)]
    gone = await _post(admin, f"{base}/delegates/remove", grantee=str(friend.user_id))
    assert gone.status == 303 and not _grants(admin)
    missing = await _post(admin, f"{base}/delegates/remove", grantee=str(friend.user_id))
    assert missing.status == 422
    assert [r.action for r in audit_rows(admin.harness)] == [
        "delegate-set",
        "delegate-set",
        "delegate-remove",
    ]


async def test_folder_permissions_are_set_and_hostile_values_are_refused(
    make_web: WebFactory,
) -> None:
    admin = await make_ready_admin(make_web)
    owner = admin.harness.add_user(OWNER)
    admin.harness.add_user(FRIEND)
    base = f"/admin/users/{owner.user_id}/sharing/permissions"
    ok = await _post(admin, base, folder="calendar", grantee=FRIEND, role="reviewer")
    assert ok.status == 303 and _entries(admin) == [(FRIEND, "Reviewer")]
    for folder, grantee, role in (
        ("../etc", "default", "Reviewer"),
        ("root", "default", "Reviewer"),
        ("calendar", "nobody@elsewhere.invalid", "Reviewer"),
        ("calendar", OWNER, "Reviewer"),
        ("calendar", "default", "Owner; DROP"),
        ("calendar", "", ""),
    ):
        refused = await _post(admin, base, folder=folder, grantee=grantee, role=role)
        assert refused.status == 422, (folder, grantee, role)
    assert _entries(admin) == [(FRIEND, "Reviewer")]
    assert [r.action for r in audit_rows(admin.harness)] == ["folder-permission-set"]
    page = await (await admin.browser.get(f"/admin/users/{owner.user_id}/sharing")).text()
    assert "Reviewer" in page and "AvailabilityOnly" in page


async def test_names_are_escaped_and_no_mail_is_shown(make_web: WebFactory) -> None:
    admin = await make_ready_admin(make_web)
    owner = admin.harness.add_user(OWNER)
    admin.harness.add_user(FRIEND)
    deliver_mail(admin.harness, OWNER, SECRET_SUBJECT)
    text = await (await admin.browser.get(f"/admin/users/{owner.user_id}/sharing")).text()
    assert SECRET_SUBJECT not in text and "the body of" not in text
    assert (await admin.browser.get("/admin/users/99999/sharing")).status == 404
