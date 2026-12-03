"""``/admin/`` (typed with a trailing slash) leads to the admin, through the gate."""

from __future__ import annotations

from ..harness import WebFactory
from .support import make_ready_admin


async def test_an_admin_typing_the_trailing_slash_lands_on_the_admin(make_web: WebFactory) -> None:
    admin = await make_ready_admin(make_web)
    response = await admin.browser.get("/admin/", allow_redirects=False)
    assert response.status in (302, 303), response.status
    assert response.headers["Location"] == "/admin"


async def test_an_anonymous_visitor_is_sent_to_sign_in_not_shown_a_404(
    make_web: WebFactory,
) -> None:
    harness = await make_web(signed_in=False)
    response = await harness.browser().get("/admin/", allow_redirects=False)
    assert response.status == 303
    assert response.headers["Location"].startswith("/signin")
