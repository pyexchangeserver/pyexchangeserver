"""The panel half: "Check the chain" compares the log with the helper's anchors and says what that
does and does not prove."""

from __future__ import annotations

from sqlalchemy import delete, select

from pyexchangeserver.adminops import audit
from pyexchangeserver.adminops.audit import Anchor
from pyexchangeserver.store import session_scope
from pyexchangeserver.store.models import AdminAudit

from .fake_helper import FakeHelper
from .support import make_ready_admin


def _record(admin, n: int) -> None:  # noqa: ANN001
    with session_scope(admin.harness.factory) as session:
        for i in range(n):
            audit.record(session, action="user-create", actor="a@x.test", target=f"t{i}")


def _anchors(admin) -> list[Anchor]:  # noqa: ANN001
    with session_scope(admin.harness.factory) as session:
        return [Anchor(r.id, r.hash) for r in session.scalars(select(AdminAudit))]


async def _verify(admin) -> str:  # noqa: ANN001
    return await (await admin.browser.get("/admin/audit?verify=1")).text()


async def test_the_check_uses_the_anchors_and_says_what_it_proves(
    make_web, helper: FakeHelper
) -> None:
    helper.absent = False
    admin = await make_ready_admin(make_web)
    _record(admin, 4)
    helper.anchors = _anchors(admin)
    page = await _verify(admin)
    assert "audit-anchors" in helper.verbs()
    assert "The chain holds" in page
    assert f"{len(helper.anchors)} row(s) were also compared" in page
    assert "What this proves" in page and "What it does not prove" in page


async def test_a_log_cut_back_after_an_anchor_is_reported(make_web, helper: FakeHelper) -> None:
    helper.absent = False
    admin = await make_ready_admin(make_web)
    _record(admin, 4)
    helper.anchors = _anchors(admin)
    last = helper.anchors[-1].id
    with session_scope(admin.harness.factory) as session:
        session.execute(delete(AdminAudit).where(AdminAudit.id >= last - 1))
    page = await _verify(admin)
    assert "The chain holds" not in page
    assert "does not match its copies" in page and "cut back" in page


async def test_a_rewritten_log_with_a_recomputed_chain_is_reported(
    make_web, helper: FakeHelper
) -> None:
    helper.absent = False
    admin = await make_ready_admin(make_web)
    _record(admin, 3)
    helper.anchors = _anchors(admin)
    with session_scope(admin.harness.factory) as session:
        rows = session.scalars(select(AdminAudit).order_by(AdminAudit.id)).all()
        rows[1].actor = "somebody-else"
        prev = ""
        for r in rows:
            r.prev_hash = prev
            r.hash = audit.row_hash(
                prev, at=r.at, actor_id=r.actor_id, actor=r.actor, ip=r.ip,
                action=r.action, target=r.target, detail=r.detail,
            )  # fmt: skip
            prev = r.hash
    page = await _verify(admin)
    assert "does not match its copies" in page and "rewritten" in page


async def test_without_the_helper_the_page_says_only_the_chain_was_checked(
    make_web, helper: FakeHelper
) -> None:
    admin = await make_ready_admin(make_web)  # the helper is absent
    _record(admin, 2)
    page = await _verify(admin)
    assert "The chain holds" in page
    assert "could not be read" in page and "only the chain was checked" in page
    assert "finds accidents, not a careful rewrite" in page
