"""Making an account and moving an alias need the step-up, and tell the admins."""

from __future__ import annotations

from sqlalchemy import select

from pyexchangeserver.store import session_scope
from pyexchangeserver.store.models import Item, UserAddress

from .support import make_ready_admin, post, user_row

NEW = {
    "kind": "User",
    "address": "evil@example.invalid",
    "display_name": "x",
    "password": "correct-horse-battery-9",
}


def _subjects(harness, user) -> list[str]:  # noqa: ANN001
    from pyexchangeserver.store import User

    with session_scope(harness.factory) as session:
        row = session.get(User, user.user_id)
        assert row is not None and row.mailbox is not None
        items = session.scalars(select(Item).where(Item.mailbox_id == row.mailbox.id)).all()
        return [str(i.subject) for i in items]


async def test_without_the_step_up_none_of_the_three_works(make_web) -> None:
    admin = await make_ready_admin(make_web, sudo=False)
    h = admin.harness
    tok = await h.csrf_token(admin.browser)
    victim = h.add_user("victim@example.invalid")
    with session_scope(h.factory) as session:
        session.add(UserAddress(user_id=victim.user_id, address="boss@example.invalid"))
    for path, data in (
        ("/admin/users", NEW),
        (f"/admin/users/{victim.user_id}/aliases/remove", {"alias": "boss@example.invalid"}),
        (f"/admin/users/{victim.user_id}/aliases", {"alias": "boss2@example.invalid"}),
    ):
        r = await post(admin.browser, path, data, token=tok)
        assert r.status == 303 and r.headers["Location"].startswith("/admin/confirm"), path
    assert user_row(h, "evil@example.invalid") is None
    with session_scope(h.factory) as session:
        owner = session.scalar(
            select(UserAddress.user_id).where(UserAddress.address == "boss@example.invalid")
        )
        assert owner == victim.user_id
        assert not session.scalar(
            select(UserAddress).where(UserAddress.address == "boss2@example.invalid")
        )


async def test_with_the_step_up_they_work_and_the_admins_and_the_owner_are_told(make_web) -> None:
    admin = await make_ready_admin(make_web)
    h = admin.harness
    tok = await h.csrf_token(admin.browser)
    victim = h.add_user("victim@example.invalid")
    r = await post(admin.browser, "/admin/users", NEW, token=tok)
    assert r.status == 303 and "notice=created" in r.headers["Location"]
    r = await post(
        admin.browser,
        f"/admin/users/{victim.user_id}/aliases",
        {"alias": "boss@example.invalid"},
        token=tok,
    )
    assert r.status == 200
    r = await post(
        admin.browser,
        f"/admin/users/{victim.user_id}/aliases/remove",
        {"alias": "boss@example.invalid"},
        token=tok,
    )
    assert r.status == 303
    mine = _subjects(h, admin.user)
    assert any(s.startswith("Account created: evil@") for s in mine), mine
    assert any("boss@example.invalid added to victim@" in s for s in mine), mine
    assert any("boss@example.invalid removed from victim@" in s for s in mine), mine
    theirs = _subjects(h, victim)
    assert any("added to victim@" in s for s in theirs) and any("removed from" in s for s in theirs)
