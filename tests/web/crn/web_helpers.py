"""Helpers of the lane's handler tests: a signed-in browser that GETs and POSTs like the page."""

from __future__ import annotations

from typing import Any

from aiohttp import ClientResponse
from aiohttp.test_utils import TestClient

from pyexchangeserver.store import session_scope
from pyexchangeserver.web.core.sessions import SessionInfo  # noqa: F401 - documented type

from ..harness import ORIGIN, WebHarness
from .conftest import Box


class Browser:
    """``harness.client`` (signed in as alice) with the CSRF token the page would carry."""

    def __init__(self, harness: WebHarness, client: TestClient | None = None) -> None:
        self.harness = harness
        self.client: Any = client or harness.client
        self.token = ""

    async def start(self) -> Browser:
        self.token = await self.harness.csrf_token(self.client)
        return self

    async def get(self, path: str, *, htmx: bool = False, **kwargs: Any) -> ClientResponse:
        headers = {"HX-Request": "true"} if htmx else {}
        return await self.client.get(path, headers=headers, allow_redirects=False, **kwargs)

    async def post(
        self, path: str, data: Any = None, *, htmx: bool = False, token: str | None = None
    ) -> ClientResponse:
        headers = {"Origin": ORIGIN, "X-CSRF-Token": self.token if token is None else token}
        if htmx:
            headers["HX-Request"] = "true"
        return await self.client.post(path, data=data or {}, headers=headers, allow_redirects=False)


async def browser_of(harness: WebHarness) -> Browser:
    return await Browser(harness).start()


def box_of(harness: WebHarness) -> Box:
    """The store of a harness as a :class:`Box` (alice's mailbox)."""
    assert harness.user is not None
    return Box(harness.factory, harness.user.mailbox_id, harness.user.user_id)


def uid(harness: WebHarness) -> int:
    """The signed-in user's id."""
    assert harness.user is not None
    return harness.user.user_id


def mailbox_row_count(harness: WebHarness) -> int:
    from sqlalchemy import func, select

    from pyexchangeserver.store import Item

    with session_scope(harness.factory) as session:
        return session.scalar(select(func.count(Item.id))) or 0
