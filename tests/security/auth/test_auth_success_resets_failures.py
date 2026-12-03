"""One valid account lets its holder guess another user's password without limit.

Attacker: another signed-in account on the same server (model 3): ``mallory@`` knows her OWN
password and nobody else's. She guesses ``alice@``'s password from ONE source address.

Attack: the shared limiter blocks an address after five DISTINCT failed credentials, but
``AuthRateLimiter.record_success`` pops the address's whole entry (failures, escalation level and
remembered bad fingerprints), whoever the success was for. So mallory interleaves a login of her
own (a cache hit on EAS/EWS, free of argon2) after every fourth guess at alice and the counter
never reaches five: every guess is verified, for as long as she cares to keep going.

Secure behaviour asserted: a success for one account must not forgive the failures made against
another. After 24 distinct wrong guesses at alice from one address (six rounds of four, each
followed by mallory's own good login), at most ten of them were verified -- the address (or the
pair address + target) is blocked after the fifth, whatever mallory does in between.

Controls (a failure is filed under the login it was made against and a success clears only its
own login's: the limit must not loosen for anyone who guesses, nor tighten for a household whose
devices hold stale passwords):

* a lone guesser is still blocked after five, and the block is the address's: the attacker's own
  good login is refused once it has fallen;
* the escalation is not forgiven either: once a block has run out, a good login of her own does not
  take the ladder back to its first rung (the next block is the one-hour one). A success of the very
  login the failures were made against does, as before;
* the household case of ``tests/server/test_auth_limit_distinct.py``: a device stuck on one stale
password
  costs one verification and blocks nobody, the household's other logins sign in, and a success of
  that very user makes the old password worth checking again;
* the same with the guesses and the logins arriving at once (the checks of one address take turns);
* a made-up login and a real one are recorded alike: the same failures, the same block, the same
  effect of somebody else's success -- the limiter names a login by how it was presented, with no
  database read;
* the pieces, on the limiter itself (what a success clears, whose share of a block it forgives, the
  failures that name no login, the bounds) and on the web's guard (``attempt_credentials`` and
  ``record_credentials_success``).
"""

from __future__ import annotations

import asyncio
import base64
import itertools
import threading
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer, make_mocked_request
from aiosmtpd.smtp import SMTP, Envelope, LoginPassword
from aiosmtpd.smtp import Session as SmtpSession
from argon2 import PasswordHasher

from pyexchangeserver.accesslog import AccessRecord
from pyexchangeserver.authlimit import FINGERPRINT_BYTES, NO_USER, AuthRateLimiter, Credential
from pyexchangeserver.autodiscover import add_autodiscover_routes
from pyexchangeserver.eas.auth import AuthError
from pyexchangeserver.eas.query import EasQuery, build_base64_query
from pyexchangeserver.eas.transport import EAS_PATH, build_eas_app
from pyexchangeserver.ews.transport import EWS_PATH, add_ews_routes
from pyexchangeserver.httpguard import HttpAuthGuard, parse_trusted_proxies
from pyexchangeserver.smtp.auth import SmtpAuthenticator
from pyexchangeserver.smtp.inbound import InboundHandler
from pyexchangeserver.store import (
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

ALICE = "alice@example.com"
MALLORY = "mallory@example.com"
BOB = "bob@example.com"
GHOST = "ghost@example.com"  # no such account
VICTIM_PW = "the-victims-long-secret"
MALLORY_PW = "mallorys-own-password"
BOB_PW = "bobs-own-password"
STALE = "the-old-password"
ATTACKER_IP = "203.0.113.50"
OTHER_IP = "198.51.100.77"
AD_PATH = "/autodiscover/autodiscover.xml"
ROUNDS = 6
GUESSES_PER_ROUND = 4  # one fewer than the limiter's threshold of five
MAX_VERIFIED = 10  # the threshold plus slack for the fix's own design
THRESHOLD = 5  # the limiter's default: distinct failed credentials before the block
M15, H1 = 900, 3600
HTTP_FRONT_ENDS = ["eas", "ews", "autodiscover"]
FRONT_ENDS = [*HTTP_FRONT_ENDS, "smtp"]

#: (login, password[, source address]) -> accepted
Login = Callable[..., Awaitable[bool]]


def _eas_url() -> str:
    query = build_base64_query(
        EasQuery(command="FolderSync", device_id="D1", device_type="T", protocol_version="16.1")
    )
    return f"{EAS_PATH}?{quote(query, safe='')}"


HTTP_PATHS = {"eas": _eas_url(), "ews": EWS_PATH, "autodiscover": AD_PATH}
_guesses = itertools.count()


def _guess() -> str:
    """A wrong password nobody has tried yet."""
    return f"guess-{next(_guesses)}"


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@dataclass
class World:
    logins: dict[str, Login]
    limiter: AuthRateLimiter
    verified: list[str]
    clock: Clock


@pytest_asyncio.fixture
async def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'a7.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as db:
        create_user(db, ALICE, VICTIM_PW)
        create_user(db, MALLORY, MALLORY_PW)
        create_user(db, BOB, BOB_PW)

    clock = Clock()
    limiter = AuthRateLimiter(clock=clock)  # the production policy, ONE instance for every surface
    guard = HttpAuthGuard(limiter, parse_trusted_proxies(["127.0.0.1"]))
    app = build_eas_app(factory, guard=guard)
    add_ews_routes(app, factory, guard=guard)
    add_autodiscover_routes(app, factory, guard=guard)
    client = TestClient(TestServer(app))
    await client.start_server()
    authenticator = SmtpAuthenticator(factory, limiter=limiter)

    def http_login(path: str) -> Login:
        async def login(name: str, password: str, ip: str = ATTACKER_IP) -> bool:
            token = base64.b64encode(f"{name}:{password}".encode()).decode()
            headers = {"Authorization": f"Basic {token}", "X-Real-IP": ip}
            response = await client.post(path, data=b"", headers=headers)
            await response.read()
            return response.status != 401

        return login

    async def smtp_login(name: str, password: str, ip: str = ATTACKER_IP) -> bool:
        loop = asyncio.new_event_loop()
        session = SmtpSession(loop)
        loop.close()
        setattr(session, "peer", (ip, 4242))  # noqa: B010 - real peers are tuples
        result = authenticator(
            SMTP(InboundHandler(factory)),
            session,
            Envelope(),
            "PLAIN",
            LoginPassword(name.encode(), password.encode()),
        )
        return bool(result.success)

    verified: list[str] = []
    lock = threading.Lock()
    real = PasswordHasher.verify

    def counting_verify(self: PasswordHasher, hash: str | bytes, password: str | bytes) -> bool:
        with lock:
            verified.append(str(password))
        return real(self, hash, password)

    monkeypatch.setattr(PasswordHasher, "verify", counting_verify)
    logins = {front_end: http_login(path) for front_end, path in HTTP_PATHS.items()}
    try:
        yield World({**logins, "smtp": smtp_login}, limiter, verified, clock)
    finally:
        await client.close()


async def _guess_at(login: Login, name: str, count: int, ip: str = ATTACKER_IP) -> None:
    """``count`` wrong passwords nobody has tried, each refused, at ``name`` from ``ip``."""
    for _ in range(count):
        assert not await login(name, _guess(), ip)


def _verified_guesses(world: World) -> list[str]:
    return [password for password in world.verified if password.startswith("guess-")]


# -- the attack --------------------------------------------------------------------------------


@pytest.mark.parametrize("front_end", FRONT_ENDS)
async def test_a_success_for_one_account_does_not_forgive_guesses_at_another(
    world: World, front_end: str
) -> None:
    login = world.logins[front_end]
    assert await login("mallory@example.com", MALLORY_PW)  # her own account works from this address

    made = 0
    for round_no in range(ROUNDS):
        for k in range(GUESSES_PER_ROUND):
            made += 1
            assert not await login("alice@example.com", f"guess-{round_no}-{k}")
        # ...and her own good login, which resets the address's whole failure count
        await login("mallory@example.com", MALLORY_PW)

    verified_guesses = [p for p in world.verified if p.startswith("guess-")]
    assert len(verified_guesses) <= MAX_VERIFIED, (
        f"{front_end}: mallory@ made {made} distinct wrong guesses at alice@ from ONE address, "
        f"interleaving a good login of her own every {GUESSES_PER_ROUND}th; "
        f"all {len(verified_guesses)} "
        f"were verified and the address was never blocked "
        f"(blocked_for={world.limiter.blocked_for(ATTACKER_IP):.0f}s; "
        "a lone guesser is blocked after 5)"
    )


# -- controls: the limit is as tight as it was ---------------------------------------------------


@pytest.mark.parametrize("front_end", FRONT_ENDS)
async def test_five_distinct_guesses_block_the_address_whatever_logins_come_between(
    world: World, front_end: str
) -> None:
    login = world.logins[front_end]
    assert await login(MALLORY, MALLORY_PW)
    for _ in range(THRESHOLD - 1):
        assert not await login(ALICE, _guess())
        assert await login(MALLORY, MALLORY_PW)  # nothing yet: the block is one guess away
    assert world.limiter.blocked_for(ATTACKER_IP) == 0
    assert not await login(ALICE, _guess())  # the fifth distinct failure

    assert 0 < world.limiter.blocked_for(ATTACKER_IP) <= M15
    assert not await login(MALLORY, MALLORY_PW)  # her own good login is refused too
    assert not await login(ALICE, VICTIM_PW)  # and so is everybody else's from this address
    assert await login(MALLORY, MALLORY_PW, OTHER_IP)  # another address is untouched
    assert len(_verified_guesses(world)) == THRESHOLD


@pytest.mark.parametrize("front_end", FRONT_ENDS)
async def test_a_success_for_one_account_does_not_take_the_ladder_down(
    world: World, front_end: str
) -> None:
    login = world.logins[front_end]
    assert await login(MALLORY, MALLORY_PW)
    await _guess_at(login, ALICE, THRESHOLD)
    assert 0 < world.limiter.blocked_for(ATTACKER_IP) <= M15
    world.clock.advance(M15 + 1)
    assert world.limiter.blocked_for(ATTACKER_IP) == 0

    # Her own login works again. It forgives her own failures, which are none, not the block that
    # the guesses at alice set off.
    assert await login(MALLORY, MALLORY_PW)
    await _guess_at(login, ALICE, THRESHOLD)
    assert M15 < world.limiter.blocked_for(ATTACKER_IP) <= H1  # the one-hour rung, not the first


@pytest.mark.parametrize("front_end", FRONT_ENDS)
async def test_the_login_that_was_guessed_at_takes_the_ladder_down_as_it_always_did(
    world: World, front_end: str
) -> None:
    """A family member mistypes five ways, waits, signs in -- and is back at the first rung. Only
    the success of the login the failures were made against does that."""
    login = world.logins[front_end]
    await _guess_at(login, BOB, THRESHOLD)
    assert 0 < world.limiter.blocked_for(ATTACKER_IP) <= M15
    world.clock.advance(M15 + 1)
    assert await login(BOB, BOB_PW)

    await _guess_at(login, BOB, THRESHOLD)
    assert 0 < world.limiter.blocked_for(ATTACKER_IP) <= M15


# -- controls: the household ---------------------------------------------------------------------


@pytest.mark.parametrize("front_end", FRONT_ENDS)
async def test_a_device_stuck_on_a_stale_password_blocks_nobody_in_the_household(
    world: World, front_end: str
) -> None:
    """``tests/server/test_auth_limit_distinct.py`` with several logins behind the one address."""
    login = world.logins[front_end]
    assert await login(BOB, BOB_PW)  # bob's laptop, same address, right password
    for _ in range(6):  # alice's old phone, retrying its saved password
        assert not await login(ALICE, STALE)
    assert world.verified.count(STALE) == 1  # checked once; the repeats were refused unchecked
    assert await login(BOB, BOB_PW)
    assert await login(ALICE, VICTIM_PW)  # alice's new password, on her laptop
    assert world.limiter.blocked_for(ATTACKER_IP) == 0

    # Her success makes the old password worth checking again (it could have become the right one).
    assert not await login(ALICE, STALE)
    assert world.verified.count(STALE) == 2
    assert world.limiter.blocked_for(ATTACKER_IP) == 0


@pytest.mark.parametrize("front_end", FRONT_ENDS)
async def test_another_logins_success_does_not_make_a_stuck_device_cost_another_check(
    world: World, front_end: str
) -> None:
    """A bad password is remembered for the login it was tried at: only a success of that login
    makes it worth checking again."""
    login = world.logins[front_end]
    for _ in range(6):
        assert not await login(ALICE, STALE)
        assert await login(BOB, BOB_PW)
    assert world.verified.count(STALE) == 1


@pytest.mark.parametrize("front_end", FRONT_ENDS)
async def test_a_stale_device_and_a_members_typos_are_not_held_against_each_other(
    world: World, front_end: str
) -> None:
    """The stale phone is one failure and no more; the typos of another member that fall short of
    five are forgiven by that member's own success."""
    login = world.logins[front_end]
    assert not await login(ALICE, STALE)
    await _guess_at(login, BOB, THRESHOLD - 2)  # bob mistypes three times: 1 + 3 = 4 failures
    assert await login(BOB, BOB_PW)  # ...and then gets it right
    await _guess_at(login, BOB, THRESHOLD - 2)  # three more typos later: 1 + 3 = 4 again
    assert world.limiter.blocked_for(ATTACKER_IP) == 0


# -- controls: guesses and logins that arrive at once ---------------------------------------------


@pytest.mark.parametrize("front_end", HTTP_FRONT_ENDS)
async def test_logins_landing_among_guesses_in_flight_forgive_none_of_them(
    world: World, front_end: str
) -> None:
    """The attack as it meets the one-at-a-time turn: the guesses are sent at once and checked one
    at a time; her own (cached) login goes in whenever four more of them have been checked."""
    login = world.logins[front_end]
    assert await login(MALLORY, MALLORY_PW)  # her credentials are in the cache now
    guesses = [_guess() for _ in range(24)]
    flood = asyncio.gather(*[login(ALICE, guess) for guess in guesses])
    seen = 0
    while not flood.done():
        checked = len([password for password in world.verified if password in guesses])
        if checked >= seen + GUESSES_PER_ROUND:
            seen = checked
            await login(MALLORY, MALLORY_PW)
        else:
            await asyncio.sleep(0.005)
    await flood

    assert len([password for password in world.verified if password in guesses]) <= MAX_VERIFIED
    assert world.limiter.blocked_for(ATTACKER_IP) > 0


# -- controls: a made-up login and a real one -----------------------------------------------------


@pytest.mark.parametrize("front_end", FRONT_ENDS)
async def test_failures_at_a_made_up_login_are_recorded_like_failures_at_a_real_one(
    world: World, front_end: str
) -> None:
    login = world.logins[front_end]
    sources = {ALICE: ATTACKER_IP, GHOST: OTHER_IP}  # a source address for each target
    for target, ip in sources.items():
        assert await login(MALLORY, MALLORY_PW, ip)
        await _guess_at(login, target, THRESHOLD - 1, ip)
        assert await login(MALLORY, MALLORY_PW, ip)  # forgives neither target's guesses
        assert world.limiter.blocked_for(ip) == 0
        assert not await login(target, _guess(), ip)  # the fifth, real login or not

    blocked = [world.limiter.blocked_for(ip) for ip in sources.values()]
    assert blocked[0] == blocked[1] > 0
    entries = [world.limiter._entries[world.limiter.key_for(ip)] for ip in sources.values()]
    state = [(e.level, len(e.offenders), len(e.bad), len(e.failures)) for e in entries]
    assert state[0] == state[1] == (1, 1, THRESHOLD, 0)
    assert all(len(tag) == FINGERPRINT_BYTES for e in entries for tag in e.offenders)


# -- the limiter ---------------------------------------------------------------------------------


def _limiter(clock: Clock | None = None, **kw: Any) -> AuthRateLimiter:
    return AuthRateLimiter(clock=clock or Clock(), **kw)


def _cred(lim: AuthRateLimiter, login: str, password: str | None = None) -> Credential:
    credential = lim.credential(login, _guess() if password is None else password)
    assert credential is not None
    return credential


def _fail(lim: AuthRateLimiter, login: str, count: int, ip: str = ATTACKER_IP) -> float:
    """``count`` failures, each a password nobody has tried, at ``login``; the longest block they
    set off (0.0 when none did)."""
    return max(lim.record_failure(ip, _cred(lim, login)) for _ in range(count))


def test_a_success_clears_the_failures_of_its_own_login_and_no_others() -> None:
    lim = _limiter()
    _fail(lim, ALICE, 3)
    _fail(lim, MALLORY, 1)
    lim.record_success(ATTACKER_IP, _cred(lim, MALLORY, MALLORY_PW))
    assert _fail(lim, ALICE, 2) == M15  # alice's three stayed: 3 + 2 = 5

    lim = _limiter()
    _fail(lim, ALICE, 2)
    _fail(lim, MALLORY, 2)
    lim.record_success(ATTACKER_IP, _cred(lim, ALICE, VICTIM_PW))
    assert _fail(lim, MALLORY, 2) == 0.0  # alice's two went, mallory's two stayed: 2 + 2 = 4
    assert _fail(lim, MALLORY, 1) == M15


def test_a_login_is_named_as_it_was_presented_in_whatever_spelling() -> None:
    lim = _limiter()
    _fail(lim, "Alice@Example.COM", 3)
    lim.record_success(ATTACKER_IP, _cred(lim, "example.com\\alice", VICTIM_PW))
    assert _fail(lim, ALICE, THRESHOLD - 1) == 0.0  # the three are gone: four is one short


def test_a_login_that_names_no_account_is_named_like_one_that_does() -> None:
    """The limiter reads no database: the tag is a function of the login as presented."""
    lim = _limiter()
    ghost, real = _cred(lim, GHOST), _cred(lim, ALICE)
    assert len(ghost.user) == len(real.user) == FINGERPRINT_BYTES
    assert ghost.user != real.user
    assert NO_USER not in (ghost.user, real.user)
    assert ghost.user == _cred(lim, "GHOST@example.com").user
    lim.record_failure(ATTACKER_IP, ghost)
    lim.record_failure(OTHER_IP, real)
    first, second = (lim._entries[lim.key_for(ip)] for ip in (ATTACKER_IP, OTHER_IP))
    assert [(type(at), len(tag)) for at, tag in first.failures] == [(float, FINGERPRINT_BYTES)]
    assert [(type(at), len(tag)) for at, tag in second.failures] == [(float, FINGERPRINT_BYTES)]
    assert first.level == second.level and len(first.bad) == len(second.bad) == 1


def test_a_success_leaves_nothing_behind_when_nothing_else_is_held() -> None:
    lim = _limiter()
    _fail(lim, ALICE, 3)
    lim.record_success(ATTACKER_IP, _cred(lim, ALICE, VICTIM_PW))
    assert len(lim) == 0
    _fail(lim, ALICE, 3)
    lim.record_success(ATTACKER_IP, _cred(lim, MALLORY, MALLORY_PW))
    assert len(lim) == 1


def test_a_success_clears_the_remembered_bad_passwords_of_its_own_login_only() -> None:
    lim = _limiter()
    alice_stale, bob_stale = _cred(lim, ALICE, STALE), _cred(lim, BOB, STALE)
    lim.record_failure(ATTACKER_IP, alice_stale)
    lim.record_failure(ATTACKER_IP, bob_stale)
    lim.record_success(ATTACKER_IP, _cred(lim, BOB, BOB_PW))
    assert not lim.is_known_bad(ATTACKER_IP, bob_stale)  # bob's own: void, as before
    assert lim.is_known_bad(ATTACKER_IP, alice_stale)  # alice's stays: bob proved nothing about it
    lim.record_success(OTHER_IP, _cred(lim, ALICE, VICTIM_PW))  # alice, from anywhere
    assert not lim.is_known_bad(ATTACKER_IP, alice_stale)


def test_a_success_from_another_address_clears_no_failure_here() -> None:
    lim = _limiter()
    _fail(lim, ALICE, THRESHOLD - 1)
    lim.record_success(OTHER_IP, _cred(lim, ALICE, VICTIM_PW))
    assert _fail(lim, ALICE, 1) == M15


def test_the_ladder_goes_down_when_the_last_offender_is_forgiven() -> None:
    clock = Clock()
    lim = _limiter(clock)
    _fail(lim, ALICE, 2)
    assert _fail(lim, BOB, 3) == M15  # both set this block off
    clock.advance(M15 + 1)
    lim.record_success(ATTACKER_IP, _cred(lim, BOB, BOB_PW))
    lim.record_success(ATTACKER_IP, _cred(lim, ALICE, VICTIM_PW))
    assert len(lim) == 0
    assert _fail(lim, MALLORY, THRESHOLD) == M15  # nobody's share is left


def test_the_ladder_stays_while_any_offender_is_not_forgiven() -> None:
    clock = Clock()
    lim = _limiter(clock)
    _fail(lim, ALICE, 2)
    assert _fail(lim, BOB, 3) == M15  # both set this block off
    clock.advance(M15 + 1)
    lim.record_success(ATTACKER_IP, _cred(lim, BOB, BOB_PW))  # alice's share is still there
    lim.record_success(ATTACKER_IP, _cred(lim, MALLORY, MALLORY_PW))  # and this is nobody's
    assert _fail(lim, MALLORY, THRESHOLD) == H1


def test_a_block_that_others_set_off_is_not_lifted_by_a_success() -> None:
    """A sign-in that was under way when the block fell (a cached login, the end of a two-step
    sign-in) must not undo it."""
    lim = _limiter()
    assert _fail(lim, ALICE, THRESHOLD) == M15
    lim.record_success(ATTACKER_IP, _cred(lim, MALLORY, MALLORY_PW))
    assert lim.blocked_for(ATTACKER_IP) > 0
    lim.record_success(ATTACKER_IP, _cred(lim, ALICE, VICTIM_PW))  # the login the block is about
    assert lim.blocked_for(ATTACKER_IP) == 0  # as it was: nobody else is left to answer for it


def test_a_failure_that_names_no_login_is_cleared_by_any_success() -> None:
    lim = _limiter()
    for _ in range(THRESHOLD - 1):
        lim.record_failure(ATTACKER_IP)  # credentials that are not UTF-8: no login to name
    lim.record_success(ATTACKER_IP, _cred(lim, BOB, BOB_PW))
    assert [lim.record_failure(ATTACKER_IP) for _ in range(THRESHOLD - 1)] == [0.0] * 4

    clock = Clock()
    lim = _limiter(clock)
    assert max(lim.record_failure(ATTACKER_IP) for _ in range(THRESHOLD)) == M15
    clock.advance(M15 + 1)
    lim.record_success(ATTACKER_IP, _cred(lim, BOB, BOB_PW))
    assert max(lim.record_failure(ATTACKER_IP) for _ in range(THRESHOLD)) == M15  # no higher rung


def test_a_success_that_names_no_login_clears_no_login_s_failures() -> None:
    lim = _limiter()
    _fail(lim, ALICE, THRESHOLD - 1)
    lim.record_success(ATTACKER_IP)
    assert _fail(lim, ALICE, 1) == M15


def test_the_offenders_of_a_key_are_bounded() -> None:
    clock = Clock()
    lim = _limiter(clock, threshold=1, max_fingerprints=3, blocks=(10.0,))
    logins = [f"user{i}@example.com" for i in range(10)]
    for name in logins:
        assert lim.record_failure(ATTACKER_IP, _cred(lim, name)) == 10.0  # every failure blocks
        clock.advance(11)
    entry = lim._entries[lim.key_for(ATTACKER_IP)]
    assert list(entry.offenders) == [_cred(lim, name).user for name in logins[-3:]]


# -- the web's guard -----------------------------------------------------------------------------


def _web_request(via: str = ATTACKER_IP) -> web.Request:
    # the trusted proxy (the test server's peer) is 127.0.0.1; the client is what X-Real-IP says
    return make_mocked_request("POST", "/signin", headers={"X-Real-IP": via}).clone(
        remote="127.0.0.1"
    )


def _web_guard() -> tuple[HttpAuthGuard, AuthRateLimiter]:
    limiter = _limiter()
    return HttpAuthGuard(limiter, parse_trusted_proxies(["127.0.0.1"])), limiter


def _web_sign_in(
    guard: HttpAuthGuard, name: str, password: str, *, right: bool, two_step: bool = False
) -> bool:
    """One password check of the web sign-in; whether the guard let it happen (it does not once
    the address is blocked). A two-step sign-in records its success when the code is accepted."""
    ran = False
    try:
        with guard.attempt_credentials(
            _web_request(),
            AccessRecord(proto="WEB"),
            name,
            password,
            record_success=not two_step,
        ):
            ran = True
            if not right:
                raise AuthError("wrong username or password")
    except AuthError:
        return ran
    if right and two_step:
        guard.record_credentials_success(_web_request(), AccessRecord(proto="WEB"), name)
    return ran


@pytest.mark.parametrize("two_step", [False, True])
def test_a_web_sign_in_of_one_user_does_not_forgive_guesses_at_another(two_step: bool) -> None:
    guard, limiter = _web_guard()
    checked = 0
    for _ in range(ROUNDS):
        for _ in range(GUESSES_PER_ROUND):
            checked += _web_sign_in(guard, ALICE, _guess(), right=False)
        _web_sign_in(guard, MALLORY, MALLORY_PW, right=True, two_step=two_step)
    assert checked == THRESHOLD
    assert limiter.blocked_for(ATTACKER_IP) > 0


@pytest.mark.parametrize("two_step", [False, True])
def test_a_web_sign_in_forgives_the_guesses_made_at_its_own_login(two_step: bool) -> None:
    guard, limiter = _web_guard()
    for _ in range(ROUNDS):
        for _ in range(GUESSES_PER_ROUND):
            assert _web_sign_in(guard, BOB, _guess(), right=False)
        assert _web_sign_in(guard, BOB, BOB_PW, right=True, two_step=two_step)
    assert limiter.blocked_for(ATTACKER_IP) == 0
