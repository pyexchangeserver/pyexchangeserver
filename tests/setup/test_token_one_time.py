"""The setup token is one-time. A second POST with the same token used to get a second
session for the rest of the hour; the row is now deleted when the first session is made."""

from __future__ import annotations

from pathlib import Path

from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.setup import state, token
from pyexchangeserver.store import session_scope

from .harness import running


async def test_the_second_use_of_a_token_is_refused(
    tmp_path: Path, factory: sessionmaker[Session]
) -> None:
    async with running(tmp_path, factory) as b:
        secret = token.mint(b.ctx.factory)
        assert (await b.post("/token", {"token": secret}, csrf=None)).status == 303
        b.http.cookie_jar.clear()  # a second browser, the same token, later
        r2 = await b.post("/token", {"token": secret}, csrf=None)
        assert r2.status == 401 and "Set-Cookie" not in r2.headers
    with session_scope(factory) as s:
        assert state.get(s, state.TOKEN) is None


async def test_a_wrong_try_leaves_the_token_alone(
    tmp_path: Path, factory: sessionmaker[Session]
) -> None:
    async with running(tmp_path, factory) as b:
        secret = token.mint(b.ctx.factory)
        assert (await b.post("/token", {"token": "nope"}, csrf=None)).status == 401
        assert (await b.post("/token", {"token": secret}, csrf=None)).status == 303


def test_redeem_is_atomic_one_winner(factory: sessionmaker[Session]) -> None:
    secret = token.mint(factory)
    assert token.redeem(factory, secret) is True
    assert token.redeem(factory, secret) is False
    assert token.check(factory, secret) is False


def test_redeem_refuses_an_expired_token_and_a_wrong_one(
    factory: sessionmaker[Session],
) -> None:
    import time

    old = token.mint(factory, now=time.time() - 3601)
    assert token.redeem(factory, old) is False
    secret = token.mint(factory)
    assert token.redeem(factory, secret + "x") is False
    assert token.redeem(factory, "") is False
    assert token.redeem(factory, secret) is True


async def test_a_newer_token_replaces_an_unused_older_one(
    tmp_path: Path, factory: sessionmaker[Session]
) -> None:
    async with running(tmp_path, factory) as b:
        first = token.mint(b.ctx.factory)
        second = token.mint(b.ctx.factory)
        assert (await b.post("/token", {"token": first}, csrf=None)).status == 401
        assert (await b.post("/token", {"token": second}, csrf=None)).status == 303
