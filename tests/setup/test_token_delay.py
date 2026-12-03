"""Nobody can lock the operator out of the wizard.

The token has 256 bits, so a block buys nothing and cost the operator the wizard: eight addresses
(one IPv6 /64 is enough) made 40 failures and every try, right or not, got a 429 for ten minutes.
Now the token is judged first and the right one always passes; a wrong one is answered after a
delay that grows with the wrong tries of that address (an IPv6 address counts as its /64); and
there is no block, per address or global."""

from __future__ import annotations

from pathlib import Path

from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.setup import token
from pyexchangeserver.setup.app import TryLimiter

from .harness import running


async def test_eight_addresses_cannot_lock_the_right_token_out(
    tmp_path: Path, factory: sessionmaker[Session]
) -> None:
    async with running(tmp_path, factory) as b:
        for i in range(8):  # eight addresses, five wrong tries each
            for _ in range(5):
                b.ctx.limiter.failed(f"2001:db8:{i}::1")
        secret = token.mint(b.ctx.factory)
        r = await b.post("/token", {"token": secret}, csrf=None)
        assert r.status == 303, r.status


async def test_a_new_token_passes_too_after_many_failures(
    tmp_path: Path, factory: sessionmaker[Session]
) -> None:
    async with running(tmp_path, factory) as b:
        for _ in range(200):
            b.ctx.limiter.failed("127.0.0.1")
        token.mint(b.ctx.factory)
        secret = token.mint(b.ctx.factory)  # setup-url again
        assert (await b.post("/token", {"token": secret}, csrf=None)).status == 303


async def test_wrong_tries_get_a_growing_delay_and_never_a_429(
    tmp_path: Path, factory: sessionmaker[Session]
) -> None:
    slept: list[float] = []

    async with running(tmp_path, factory) as b:

        async def fake_sleep(seconds: float) -> None:
            slept.append(seconds)

        b.ctx.sleep = fake_sleep
        token.mint(factory)
        for _ in range(12):
            assert (await b.post("/token", {"token": "wrong"}, csrf=None)).status == 401
    assert len(slept) == 12 - 3  # the first three slips are free
    delays = slept
    assert delays == sorted(delays) and delays[-1] > delays[0]
    assert max(delays) <= 10  # bounded: an operator typing wrong is held up seconds, not minutes


def test_a_ipv6_address_counts_as_its_slash_64() -> None:
    limiter = TryLimiter()
    for i in range(10):
        limiter.failed(f"2001:db8:1:2:{i}::1")
    assert limiter.delay("2001:db8:1:2:ffff::9") > 0  # the same /64
    assert limiter.delay("2001:db8:1:3::1") == 0  # another one
    assert limiter.delay("203.0.113.9") == 0


def test_an_ipv4_mapped_address_is_the_ipv4_address() -> None:
    limiter = TryLimiter()
    for _ in range(10):
        limiter.failed("::ffff:203.0.113.9")
    assert limiter.delay("203.0.113.9") > 0


def test_failures_age_out_and_nothing_is_blocked() -> None:
    now = [0.0]
    limiter = TryLimiter(clock=lambda: now[0])
    for _ in range(50):
        limiter.failed("203.0.113.9")
    assert limiter.delay("203.0.113.9") <= 10
    assert not hasattr(limiter, "blocked")
    now[0] += 601
    assert limiter.delay("203.0.113.9") == 0


def test_the_table_stays_bounded_under_many_addresses() -> None:
    limiter = TryLimiter()
    for i in range(20000):
        limiter.failed(f"2001:db8:{i // 65536:x}:{i % 65536:x}::1")
    assert limiter.size() <= 4096 + 1
