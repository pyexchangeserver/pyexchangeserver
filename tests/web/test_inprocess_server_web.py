"""``InProcessServer(web=True)``: the web UI beside EAS/EWS over one store and one bus."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient
from sqlalchemy import func, select

from inprocess_server import Account, InProcessServer
from pyexchangeserver.store import User, session_scope
from pyexchangeserver.web.core.app import BUS_KEY, CONFIG_KEY

ALICE = Account("alice@example.com")


async def _sign_in(client: TestClient, server: InProcessServer, account: Account) -> None:
    """The real sign-in flow against the web test server (form, CSRF token, POST)."""
    assert server.web_origin is not None
    form = await (await client.get("/signin")).text()
    token = re.search(r'name="csrf_token" value="([0-9a-f]+)"', form)
    assert token
    response = await client.post(
        "/signin",
        data={
            "csrf_token": token.group(1),
            "username": account.address,
            "password": account.password,
        },
        headers={"Origin": server.web_origin},
        allow_redirects=False,
    )
    assert response.status == 303 and response.headers["Location"] == "/"


async def test_web_false_is_what_it_always_was(tmp_path: Path) -> None:
    async with InProcessServer(tmp_path, [ALICE]) as server:
        assert server.web_app is None and server.web_origin is None
        with pytest.raises(RuntimeError):
            server.web_http()
        response = await server.http().options("/Microsoft-Server-ActiveSync")
        assert response.status == 200
        assert server.bus is not None


async def test_web_true_serves_the_web_ui_on_a_second_server(tmp_path: Path) -> None:
    async with InProcessServer(tmp_path, [ALICE], web=True) as server:
        assert server.web_app is not None and server.web_origin is not None
        # EAS still answers on the first server
        eas = await server.http().options("/Microsoft-Server-ActiveSync")
        assert eas.status == 200
        # the web app answers on its own server, not the EAS one
        web_client = server.web_http()
        anonymous = await web_client.get("/")  # redirected to the sign-in page
        assert anonymous.status == 200 and "Your apps" not in await anonymous.text()
        await _sign_in(web_client, server, ALICE)
        page = await web_client.get("/")
        assert page.status == 200 and "Your apps" in await page.text()
        assert (await server.http().get("/mail")).status == 404
        assert (await web_client.get("/Microsoft-Server-ActiveSync")).status == 404


async def test_the_web_app_shares_the_bus_and_the_store(tmp_path: Path) -> None:
    async with InProcessServer(tmp_path, [ALICE], web=True) as server:
        assert server.web_app is not None
        assert server.web_app[BUS_KEY] is server.bus
        assert server.web_app[CONFIG_KEY].web_dev is True
        # the web's reads see what the shared factory wrote (read-only engine over the same file)
        from pyexchangeserver.web.core.app import DBWORK_KEY

        dbwork = server.web_app[DBWORK_KEY]
        count = await dbwork.read(lambda s: s.scalar(select(func.count()).select_from(User)))
        assert count == 1
        with session_scope(server.factory) as session:
            from pyexchangeserver.store import create_user

            create_user(session, "bob@example.com", "pw")
        assert await dbwork.read(lambda s: s.scalar(select(func.count()).select_from(User))) == 2


async def test_a_post_to_the_web_test_server_checks_the_origin_it_was_built_with(
    tmp_path: Path,
) -> None:
    async with InProcessServer(tmp_path, [ALICE], web=True) as server:
        client = server.web_http()
        assert server.web_origin is not None
        assert server.web_origin.startswith("http://127.0.0.1:")
        headers = {"Origin": server.web_origin}
        # anonymous: sent to the sign-in page, the handler is never reached
        anonymous = await client.post("/signout", headers=headers, allow_redirects=False)
        assert anonymous.status == 303 and anonymous.headers["Location"] == "/signin"
        # signed in, but with no CSRF token: refused
        await _sign_in(client, server, ALICE)
        assert (await client.post("/mail", headers=headers)).status == 403
        wrong_origin = {"Origin": "https://evil.example", "X-CSRF-Token": "x"}
        assert (await client.post("/mail", headers=wrong_origin)).status == 403
