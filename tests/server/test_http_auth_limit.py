"""Auth-failure limiting for EAS / EWS / Autodiscover behind the trusted proxy.

``PYEXCHANGE_TRUSTED_PROXIES`` (default empty = OFF, byte-identical behaviour) names the
reverse proxy whose ``X-Real-IP`` / ``X-Forwarded-For`` are believed; the shared
:class:`AuthRateLimiter` (the SMTP instance) is then keyed on the derived client IP
around the credential check of all three HTTP endpoints. The test server's TCP peer is
always 127.0.0.1, so "the proxy" here is ``127.0.0.1`` and a client is whatever
``X-Real-IP`` says.
"""

from __future__ import annotations

import base64
import itertools
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

import pytest
import pytest_asyncio
from aiohttp import ClientResponse, web
from aiohttp.test_utils import TestClient, TestServer, make_mocked_request
from multidict import CIMultiDict
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver import __main__ as server_main
from pyexchangeserver.authlimit import AuthRateLimiter
from pyexchangeserver.autodiscover import add_autodiscover_routes
from pyexchangeserver.config import Config
from pyexchangeserver.eas import auth as eas_auth
from pyexchangeserver.eas.query import EasQuery, build_base64_query
from pyexchangeserver.eas.transport import EAS_PATH, build_eas_app
from pyexchangeserver.ews.transport import EWS_PATH, add_ews_routes
from pyexchangeserver.httpguard import HttpAuthGuard, client_ip, parse_trusted_proxies
from pyexchangeserver.store import (
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

AD_PATH = "/autodiscover/autodiscover.xml"
PW = "correct-horse"
CLIENT_A = "203.0.113.9"
CLIENT_B = "198.51.100.7"
M15, H1 = 900, 3600


def _basic(user: str, password: str) -> dict[str, str]:
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


GOOD = _basic("alice@example.com", PW)
BAD = _basic("alice@example.com", "wrong")
UNKNOWN = _basic("mallory@example.com", "wrong")


def _eas_url() -> str:
    query = build_base64_query(
        EasQuery(command="FolderSync", device_id="D1", device_type="T", protocol_version="16.1")
    )
    return f"{EAS_PATH}?{quote(query, safe='')}"


ENDPOINTS = [
    pytest.param(_eas_url(), 'Basic realm="ActiveSync"', id="eas"),
    pytest.param(EWS_PATH, 'Basic realm="pyexchangeserver"', id="ews"),
    pytest.param(AD_PATH, 'Basic realm="pyexchangeserver"', id="autodiscover"),
]


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@dataclass
class Env:
    client: TestClient
    limiter: AuthRateLimiter
    clock: Clock


@pytest.fixture
def factory(tmp_path: Path) -> sessionmaker[Session]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'http-rl.db'}")
    init_schema(engine)
    f = create_session_factory(engine)
    with session_scope(f) as db:
        create_user(db, "alice@example.com", PW)
    return f


@pytest.fixture
def argon_calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Spy on the argon2 verification every surface's ``authenticate`` goes through."""
    calls: list[str] = []
    real = eas_auth.verify_password

    def spy(hashed: str, password: str) -> bool:
        calls.append(password)
        return real(hashed, password)

    monkeypatch.setattr(eas_auth, "verify_password", spy)
    return calls


async def _serve(
    factory: sessionmaker[Session], guard: HttpAuthGuard | None
) -> tuple[TestClient, web.Application]:
    """EAS + Autodiscover + EWS on ONE app, as ``__main__`` serves them."""
    app = build_eas_app(factory, guard=guard)
    add_autodiscover_routes(app, factory, guard=guard)
    add_ews_routes(app, factory, guard=guard)
    client = TestClient(TestServer(app))
    await client.start_server()
    return client, app


@pytest_asyncio.fixture
async def env(factory: sessionmaker[Session]) -> AsyncIterator[Env]:
    """The limiter is on, with 127.0.0.1 (the test server's peer) as the trusted proxy."""
    clock = Clock()
    limiter = AuthRateLimiter(clock=clock)
    guard = HttpAuthGuard(limiter, parse_trusted_proxies(["127.0.0.1"]))
    client, _app = await _serve(factory, guard)
    try:
        yield Env(client, limiter, clock)
    finally:
        await client.close()


async def _post(
    client: TestClient, path: str, creds: dict[str, str], via: str | None = CLIENT_A
) -> ClientResponse:
    headers = dict(creds)
    if via is not None:
        headers["X-Real-IP"] = via
    # A junk body: with good credentials the handler is reached (and answers 400/200),
    # with bad ones the 401 comes first; only "401 or not" matters here.
    resp = await client.post(path, data=b"x", headers=headers)
    await resp.read()
    return resp


_guesses = itertools.count()


def _guess() -> dict[str, str]:
    """A wrong password nobody has tried yet. The limiter counts DISTINCT failed credentials
    (a device repeating one stale password never counts twice -- see
    tests/server/test_auth_limit_distinct.py), so tripping it takes brute-force-shaped input."""
    return _basic("alice@example.com", f"wrong-{next(_guesses)}")


async def _fail(env: Env, path: str, times: int, via: str | None = CLIENT_A) -> None:
    for _ in range(times):
        assert (await _post(env.client, path, _guess(), via)).status == 401


# --- client_ip: the derivation ------------------------------------------------


def _request(remote: str | None, **headers: str) -> web.Request:
    hdrs = {k.replace("_", "-"): v for k, v in headers.items()}
    req = make_mocked_request("POST", "/", headers=hdrs)
    # aiohttp types `remote` as `str`, but a UNIX-socket peer really is `None` at runtime.
    return req.clone(remote=remote)  # ty: ignore[invalid-argument-type]


def _trusted(*entries: str):  # noqa: ANN202
    return parse_trusted_proxies(entries)


def test_untrusted_peer_ignores_every_header() -> None:
    req = _request("192.0.2.50", X_Real_IP="1.2.3.4", X_Forwarded_For="5.6.7.8")
    assert client_ip(req, _trusted("172.17.0.1")) == "192.0.2.50"
    # No trusted proxy at all: also the peer, whatever the headers claim.
    assert client_ip(req, ()) == "192.0.2.50"


def test_trusted_peer_uses_x_real_ip() -> None:
    req = _request("172.17.0.1", X_Real_IP=CLIENT_A, X_Forwarded_For="5.6.7.8, 9.9.9.9")
    assert client_ip(req, _trusted("172.17.0.1")) == CLIENT_A


def test_trusted_peer_without_x_real_ip_uses_the_last_forwarded_hop() -> None:
    req = _request("172.17.0.1", X_Forwarded_For="6.6.6.6, 5.5.5.5 ,  203.0.113.9 ")
    assert client_ip(req, _trusted("172.17.0.1")) == CLIENT_A


def test_last_hop_of_repeated_forwarded_headers() -> None:
    headers = CIMultiDict(
        [("X-Forwarded-For", "6.6.6.6"), ("X-Forwarded-For", "1.1.1.1, 203.0.113.9")]
    )
    req = make_mocked_request("POST", "/", headers=headers).clone(remote="172.17.0.1")
    assert client_ip(req, _trusted("172.17.0.1")) == CLIENT_A


def test_unparseable_x_real_ip_falls_back_to_forwarded_then_peer() -> None:
    trusted = _trusted("172.17.0.1")
    req = _request("172.17.0.1", X_Real_IP="not-an-ip", X_Forwarded_For="1.1.1.1, 203.0.113.9")
    assert client_ip(req, trusted) == CLIENT_A
    req = _request("172.17.0.1", X_Real_IP="not-an-ip", X_Forwarded_For="1.1.1.1, garbage")
    assert client_ip(req, trusted) == "172.17.0.1"
    assert client_ip(_request("172.17.0.1", X_Forwarded_For="1.1.1.1, "), trusted) == "172.17.0.1"
    assert client_ip(_request("172.17.0.1"), trusted) == "172.17.0.1"


@pytest.mark.parametrize(
    "value",
    ["203.0.113.9:443", "203.0.113.9, 1.1.1.1", "unknown", "", "999.1.1.1", "1.2.3", "a\r\nb"],
)
def test_malformed_x_real_ip_is_never_believed(value: str) -> None:
    req = _request("172.17.0.1", X_Real_IP=value)
    assert client_ip(req, _trusted("172.17.0.1")) == "172.17.0.1"


def test_cidr_trusted_ranges_and_ipv6() -> None:
    trusted = _trusted("172.17.0.0/16", "fd00::/8")
    assert client_ip(_request("172.17.5.5", X_Real_IP=CLIENT_A), trusted) == CLIENT_A
    assert client_ip(_request("172.18.0.1", X_Real_IP=CLIENT_A), trusted) == "172.18.0.1"
    assert client_ip(_request("fd00::7", X_Real_IP="2001:db8::5"), trusted) == "2001:db8::5"
    assert client_ip(_request("2001:db8::1", X_Real_IP=CLIENT_A), trusted) == "2001:db8::1"


def test_ipv4_mapped_peer_and_zone_id_are_normalised() -> None:
    trusted = _trusted("172.17.0.1")
    assert client_ip(_request("::ffff:172.17.0.1", X_Real_IP=CLIENT_A), trusted) == CLIENT_A
    assert client_ip(_request("::ffff:192.0.2.1"), trusted) == "192.0.2.1"
    assert client_ip(_request("fe80::1%eth0"), trusted) == "fe80::1"


def test_peer_that_is_not_an_ip_has_no_client_ip() -> None:
    assert client_ip(_request(None, X_Real_IP=CLIENT_A), _trusted("172.17.0.1")) is None
    assert client_ip(_request("/run/app.sock", X_Real_IP=CLIENT_A), _trusted("172.17.0.1")) is None


# --- config -------------------------------------------------------------------


@pytest.mark.parametrize(
    "host,proxies",
    [
        ("0.0.0.0", ""),
        ("::", "10.0.0.1"),
        ("127.0.0.1,0.0.0.0", "10.0.0.1"),
        ("10.0.0.2", ""),
        ("10.0.0.2", "invalid"),
    ],
)
def test_main_refuses_unsafe_exchange_http_binds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    host: str,
    proxies: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("PYEXCHANGE_DATABASE_URL", f"sqlite+pysqlite:///{tmp_path / 'server.db'}")
    monkeypatch.setenv("PYEXCHANGE_HTTP_HOST", host)
    monkeypatch.setenv("PYEXCHANGE_TRUSTED_PROXIES", proxies)
    monkeypatch.setattr(server_main, "_configure_logging", lambda _config: None)
    monkeypatch.setattr(server_main.web, "run_app", lambda *_a, **_kw: pytest.fail("started"))
    with pytest.raises(SystemExit) as refused:
        server_main.main([])
    assert refused.value.code == 2
    assert "PYEXCHANGE_HTTP_HOST" in caplog.text and "PYEXCHANGE_TLS_CERT" in caplog.text


def test_only_the_private_listener_is_eligible_for_plain_http_behind_a_proxy() -> None:
    config = Config(
        http_host=("10.0.0.2",),
        trusted_proxies=("10.0.0.1/32",),
        web_port=8444,
        web_host=("0.0.0.0",),
    )
    (error,) = config.listener_startup_errors()
    assert "PYEXCHANGE_WEB_HOST" in error


def test_standalone_https_uses_the_socket_peer_and_requires_rate_limiting() -> None:
    tls = {"HTTP_HOST": "0.0.0.0", "TLS_CERT": "/c", "TLS_KEY": "/k"}
    config = Config.from_env(tls)
    assert config.listener_startup_errors() == ()
    guard = HttpAuthGuard.from_config(config, AuthRateLimiter())
    assert guard.client_address(_request(CLIENT_A, X_Real_IP=CLIENT_B)) == CLIENT_A
    unsafe = Config.from_env({**tls, "AUTH_LIMIT": "0"})
    (error,) = unsafe.listener_startup_errors()
    assert "PYEXCHANGE_AUTH_LIMIT" in error


def test_config_default_is_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PYEXCHANGE_TRUSTED_PROXIES", raising=False)
    c = Config.from_env()
    assert c.trusted_proxies == () and c.trusted_proxies_ignored == ()
    assert HttpAuthGuard.from_config(c, AuthRateLimiter()).enabled is False


def test_config_parses_ips_and_cidrs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "PYEXCHANGE_TRUSTED_PROXIES", " 172.17.0.1, 10.0.0.9/8 ,fd00::/8,,172.17.0.1,nonsense,1.2.3"
    )
    c = Config.from_env()
    assert c.trusted_proxies == ("172.17.0.1/32", "10.0.0.0/8", "fd00::/8")
    assert c.trusted_proxies_ignored == ("nonsense", "1.2.3")
    assert HttpAuthGuard.from_config(c, AuthRateLimiter()).enabled is True


def test_only_invalid_entries_leave_the_feature_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYEXCHANGE_TRUSTED_PROXIES", "nonsense")
    c = Config.from_env()
    assert c.trusted_proxies == ()
    assert HttpAuthGuard.from_config(c, AuthRateLimiter()).enabled is False


# --- the three endpoints --------------------------------------------------------


@pytest.mark.parametrize("path,challenge", ENDPOINTS)
async def test_blocked_client_gets_401_even_with_the_right_password_and_no_argon2(
    env: Env, argon_calls: list[str], path: str, challenge: str
) -> None:
    await _fail(env, path, 5)
    assert len(argon_calls) == 5
    assert env.limiter.blocked_for(CLIENT_A) > 0
    for creds in (GOOD, BAD, UNKNOWN):
        resp = await _post(env.client, path, creds)
        assert resp.status == 401
        assert resp.headers["WWW-Authenticate"] == challenge
    assert len(argon_calls) == 5  # the blocked attempts never reached argon2


@pytest.mark.parametrize("path,challenge", ENDPOINTS)
async def test_blocked_response_is_identical_to_a_plain_wrong_password(
    env: Env, path: str, challenge: str
) -> None:
    plain = await _post(env.client, path, BAD, CLIENT_B)
    plain_body = await plain.read()
    await _fail(env, path, 5)
    blocked = await _post(env.client, path, GOOD)
    assert (blocked.status, await blocked.read()) == (plain.status, plain_body) == (401, b"")
    assert blocked.headers["WWW-Authenticate"] == plain.headers["WWW-Authenticate"] == challenge
    assert set(blocked.headers) == set(plain.headers)


@pytest.mark.parametrize("path,challenge", ENDPOINTS)
async def test_other_clients_are_unaffected_by_a_blocked_one(
    env: Env, path: str, challenge: str
) -> None:
    await _fail(env, path, 5)
    assert (await _post(env.client, path, GOOD, CLIENT_A)).status == 401
    assert (await _post(env.client, path, GOOD, CLIENT_B)).status != 401


@pytest.mark.parametrize("path,challenge", ENDPOINTS)
async def test_unknown_user_and_bad_password_both_count(
    env: Env, path: str, challenge: str
) -> None:
    for creds in (
        _guess(),
        _basic("mallory@example.com", "wrong-1"),
        _guess(),
        _basic("mallory@example.com", "wrong-2"),
        _guess(),
    ):
        assert (await _post(env.client, path, creds)).status == 401
    assert env.limiter.blocked_for(CLIENT_A) > 0


@pytest.mark.parametrize("path,challenge", ENDPOINTS)
async def test_no_credential_challenges_never_count(env: Env, path: str, challenge: str) -> None:
    """Apple's first leg (no Authorization header) is not a failure; neither is a header that
    carries no Basic credentials at all."""
    for _ in range(30):
        resp = await _post(env.client, path, {})
        assert resp.status == 401 and resp.headers["WWW-Authenticate"] == challenge
    for header in ("Bearer abc", "Basic", "Basic !!!not-base64", "Basic Zm9v"):  # last: no ':'
        for _ in range(6):
            assert (await _post(env.client, path, {"Authorization": header})).status == 401
    assert env.limiter.blocked_for(CLIENT_A) == 0.0
    assert len(env.limiter) == 0
    assert (await _post(env.client, path, GOOD)).status != 401


@pytest.mark.parametrize("path,challenge", ENDPOINTS)
async def test_success_resets_the_budget(env: Env, path: str, challenge: str) -> None:
    await _fail(env, path, 4)
    assert (await _post(env.client, path, GOOD)).status != 401
    await _fail(env, path, 4)
    assert env.limiter.blocked_for(CLIENT_A) == 0.0
    assert (await _post(env.client, path, GOOD)).status != 401


@pytest.mark.parametrize("path,challenge", ENDPOINTS)
async def test_an_auth_cache_hit_counts_as_a_success(
    env: Env, argon_calls: list[str], path: str, challenge: str
) -> None:
    assert (await _post(env.client, path, GOOD)).status != 401  # warms the cache (1 argon2)
    warm = len(argon_calls)
    await _fail(env, path, 4)
    assert (await _post(env.client, path, GOOD)).status != 401
    # The 4 failures above each ran argon2; the cache-hit success did not...
    assert len(argon_calls) == warm + 4
    # ...yet it reset the counter, so four more failures still do not block.
    await _fail(env, path, 4)
    assert env.limiter.blocked_for(CLIENT_A) == 0.0


async def test_the_budget_is_shared_across_the_three_endpoints(env: Env) -> None:
    for path in (_eas_url(), EWS_PATH, AD_PATH, _eas_url(), EWS_PATH):
        assert (await _post(env.client, path, _guess())).status == 401
    assert env.limiter.blocked_for(CLIENT_A) > 0
    for path in (_eas_url(), EWS_PATH, AD_PATH):
        assert (await _post(env.client, path, GOOD)).status == 401


# --- distinct credentials -------------------------------------------------

STALE = "the-old-password"
STALE_CREDS = _basic("alice@example.com", STALE)


@pytest.mark.parametrize("path,challenge", ENDPOINTS)
async def test_a_stuck_device_never_blocks_the_household_and_costs_one_verification(
    env: Env, argon_calls: list[str], path: str, challenge: str
) -> None:
    """One device retrying a stale saved password, 50 times, from the shared public IP."""
    for _ in range(50):
        resp = await _post(env.client, path, STALE_CREDS)
        assert resp.status == 401 and resp.headers["WWW-Authenticate"] == challenge
    assert argon_calls == [STALE]  # verified once; the 49 repeats skipped argon2
    assert env.limiter.blocked_for(CLIENT_A) == 0.0
    # The phone/laptop with the CORRECT password, same IP, is let in.
    assert (await _post(env.client, path, GOOD)).status != 401


@pytest.mark.parametrize("path,challenge", ENDPOINTS)
async def test_the_correct_device_keeps_working_while_another_is_stuck(
    env: Env, path: str, challenge: str
) -> None:
    for _ in range(20):
        assert (await _post(env.client, path, STALE_CREDS)).status == 401
        assert (await _post(env.client, path, GOOD)).status != 401
    assert env.limiter.blocked_for(CLIENT_A) == 0.0


@pytest.mark.parametrize("path,challenge", ENDPOINTS)
async def test_repeated_unknown_user_never_blocks_either(
    env: Env, path: str, challenge: str
) -> None:
    for _ in range(30):
        assert (await _post(env.client, path, UNKNOWN)).status == 401
    assert env.limiter.blocked_for(CLIENT_A) == 0.0


async def test_a_success_of_the_user_re_arms_verification_of_the_old_password(
    env: Env, argon_calls: list[str]
) -> None:
    for _ in range(3):
        assert (await _post(env.client, EWS_PATH, STALE_CREDS)).status == 401
    assert argon_calls == [STALE]
    # alice logs in (from another client address); the "known bad" memory is void.
    assert (await _post(env.client, EWS_PATH, GOOD, CLIENT_B)).status != 401
    assert (await _post(env.client, EWS_PATH, STALE_CREDS)).status == 401
    assert argon_calls == [STALE, PW, STALE]


async def test_the_known_bad_memory_expires_with_the_window(
    env: Env, argon_calls: list[str]
) -> None:
    assert (await _post(env.client, EWS_PATH, STALE_CREDS)).status == 401
    assert (await _post(env.client, EWS_PATH, STALE_CREDS)).status == 401
    assert argon_calls == [STALE]
    env.clock.advance(M15 + 1)
    assert (await _post(env.client, EWS_PATH, STALE_CREDS)).status == 401
    assert argon_calls == [STALE, STALE]


async def test_distinct_guesses_are_still_blocked_even_amid_repeats(env: Env) -> None:
    """Repeats of the stale password add nothing, but they do not shield brute force: the stale
    credential counts once, so it takes four MORE distinct guesses to reach five."""
    for _ in range(10):
        assert (await _post(env.client, EWS_PATH, STALE_CREDS)).status == 401
    for _ in range(3):
        await _fail(env, EWS_PATH, 1)
        for _ in range(10):
            assert (await _post(env.client, EWS_PATH, STALE_CREDS)).status == 401
    assert env.limiter.blocked_for(CLIENT_A) == 0.0  # 1 stale + 3 guesses = 4 distinct
    await _fail(env, EWS_PATH, 1)  # the fifth distinct credential
    assert env.limiter.blocked_for(CLIENT_A) > 0
    assert (await _post(env.client, EWS_PATH, GOOD)).status == 401


async def test_the_block_expires(env: Env) -> None:
    await _fail(env, EWS_PATH, 5)
    assert (await _post(env.client, EWS_PATH, GOOD)).status == 401
    env.clock.advance(M15 + 1)
    assert (await _post(env.client, EWS_PATH, GOOD)).status != 401


async def test_requests_rejected_while_blocked_do_not_escalate_the_ladder(env: Env) -> None:
    await _fail(env, EWS_PATH, 5)
    for _ in range(25):  # a bot hammering through the block
        assert (await _post(env.client, EWS_PATH, BAD)).status == 401
    env.clock.advance(M15 + 1)
    await _fail(env, EWS_PATH, 5)
    # Second offence = the 1 h rung, not a higher one the hammering would have climbed.
    assert H1 - 5 <= env.limiter.blocked_for(CLIENT_A) <= H1


async def test_ipv6_clients_share_their_slash_64(env: Env) -> None:
    await _fail(env, EWS_PATH, 5, via="2001:db8:1:2::1")
    assert (await _post(env.client, EWS_PATH, GOOD, "2001:db8:1:2::ffff")).status == 401
    assert (await _post(env.client, EWS_PATH, GOOD, "2001:db8:1:3::1")).status != 401


async def test_the_forwarded_for_fallback_keys_on_the_last_hop(env: Env) -> None:
    async def post(creds: dict[str, str], xff: str) -> int:
        resp = await env.client.post(EWS_PATH, data=b"x", headers={**creds, "X-Forwarded-For": xff})
        return resp.status

    for forged in ("1.1.1.1", "2.2.2.2", "3.3.3.3", "4.4.4.4", "5.5.5.5"):
        # The client forges the leading hops; the proxy-appended last hop is what counts.
        assert await post(_guess(), f"{forged}, {CLIENT_A}") == 401
    assert env.limiter.blocked_for(CLIENT_A) > 0
    assert await post(GOOD, f"9.9.9.9, {CLIENT_A}") == 401
    assert await post(GOOD, f"{CLIENT_A}, {CLIENT_B}") != 401


async def test_the_block_is_logged_at_warning_with_the_client_ip(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="pyexchangeserver.authlimit")
    await _fail(env, EWS_PATH, 5)
    blocks = [r for r in caplog.records if r.name == "pyexchangeserver.authlimit"]
    assert [r.levelno for r in blocks] == [logging.WARNING]
    assert CLIENT_A in blocks[0].getMessage() and "127.0.0.1" not in blocks[0].getMessage()
    caplog.clear()
    for _ in range(10):  # rejections while blocked are not logged (flood amplifier)
        await _post(env.client, EWS_PATH, GOOD)
    assert not [r for r in caplog.records if r.name == "pyexchangeserver.authlimit"]


# --- the limiter is the SHARED instance ---------------------------------------


async def test_web_failures_and_smtp_share_one_budget(env: Env, factory) -> None:  # noqa: ANN001
    """The guard holds the same limiter object SMTP is handed: a web block is a block
    for SMTP AUTH from that address too, and vice versa."""
    import asyncio

    from aiosmtpd.smtp import SMTP, Envelope, LoginPassword
    from aiosmtpd.smtp import Session as SmtpSession

    from pyexchangeserver.smtp.auth import AUTH_BLOCKED_REPLY, SmtpAuthenticator
    from pyexchangeserver.smtp.inbound import InboundHandler

    def smtp_auth(ip: str, password: str):  # noqa: ANN202
        loop = asyncio.new_event_loop()
        session = SmtpSession(loop)
        loop.close()
        setattr(session, "peer", (ip, 4242))  # noqa: B010
        return SmtpAuthenticator(factory, limiter=env.limiter)(
            SMTP(InboundHandler(factory)),
            session,
            Envelope(),
            "LOGIN",
            LoginPassword(b"alice@example.com", password.encode()),
        )

    for i in range(3):
        assert not smtp_auth(CLIENT_A, f"wrong-smtp-{i}").success  # 3 SMTP failures...
    await _fail(env, EWS_PATH, 2)  # ...+ 2 web failures = blocked
    assert env.limiter.blocked_for(CLIENT_A) > 0
    blocked = smtp_auth(CLIENT_A, PW)
    assert blocked.success is False and blocked.message == AUTH_BLOCKED_REPLY


def test_main_builds_one_limiter_and_hands_it_to_the_web_guard(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    built: list[AuthRateLimiter] = []
    real = AuthRateLimiter.from_config.__func__  # type: ignore[attr-defined]

    def spy(cls: type[AuthRateLimiter], config: Config) -> AuthRateLimiter:
        built.append(real(cls, config))
        return built[-1]

    monkeypatch.setattr(AuthRateLimiter, "from_config", classmethod(spy))
    monkeypatch.setenv("PYEXCHANGE_DATABASE_URL", f"sqlite+pysqlite:///{tmp_path / 'm.db'}")
    monkeypatch.setenv("PYEXCHANGE_TRUSTED_PROXIES", "127.0.0.1")
    monkeypatch.setattr(server_main, "_configure_logging", lambda _config: None)
    captured: list[web.Application] = []
    monkeypatch.setattr(server_main.web, "run_app", lambda app, **_kw: captured.append(app))
    assert server_main.main([]) == 0
    assert len(built) == 1  # one instance for SMTP/MSA (on_startup) and the web guard


async def test_the_served_app_from_main_limits_when_trusted_proxies_is_set(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    url = f"sqlite+pysqlite:///{tmp_path / 'main.db'}"
    monkeypatch.setenv("PYEXCHANGE_DATABASE_URL", url)
    monkeypatch.setenv("PYEXCHANGE_TRUSTED_PROXIES", "127.0.0.1")
    monkeypatch.setattr(server_main, "_configure_logging", lambda _config: None)
    captured: list[web.Application] = []
    monkeypatch.setattr(server_main.web, "run_app", lambda app, **_kw: captured.append(app))
    assert server_main.main([]) == 0
    (app,) = captured
    app.on_startup.clear()
    with session_scope(create_session_factory(create_db_engine(url))) as session:
        create_user(session, "alice@example.com", PW)
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        for path in (_eas_url(), EWS_PATH, AD_PATH, _eas_url(), EWS_PATH):
            assert (await _post(client, path, _guess())).status == 401
        for path in (_eas_url(), EWS_PATH, AD_PATH):
            assert (await _post(client, path, GOOD)).status == 401  # blocked
            assert (await _post(client, path, GOOD, CLIENT_B)).status != 401
    finally:
        await client.close()


# --- feature off / untrusted peers ---------------------------------------------


async def _client_for(factory: sessionmaker[Session], guard: HttpAuthGuard | None) -> TestClient:
    client, _app = await _serve(factory, guard)
    return client


@pytest.mark.parametrize("path,challenge", ENDPOINTS)
@pytest.mark.parametrize("which", ["no-guard", "empty-trusted-set", "no-limiter"])
async def test_feature_off_never_limits(
    factory: sessionmaker[Session],
    argon_calls: list[str],
    path: str,
    challenge: str,
    which: str,
) -> None:
    guard = {
        "no-guard": None,
        "empty-trusted-set": HttpAuthGuard(AuthRateLimiter(), ()),
        "no-limiter": HttpAuthGuard(None, parse_trusted_proxies(["127.0.0.1"])),
    }[which]
    client = await _client_for(factory, guard)
    try:
        for _ in range(12):
            assert (await _post(client, path, BAD)).status == 401
        assert (await _post(client, path, GOOD)).status != 401  # still the right password works
    finally:
        await client.close()
    assert len(argon_calls) == 13  # every attempt was verified: nothing was short-circuited


async def test_a_disabled_limiter_never_blocks_but_the_ip_is_still_derived(
    factory: sessionmaker[Session], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="pyexchangeserver.access")
    guard = HttpAuthGuard(AuthRateLimiter(enabled=False), parse_trusted_proxies(["127.0.0.1"]))
    client = await _client_for(factory, guard)
    try:
        for _ in range(8):
            assert (await _post(client, EWS_PATH, BAD)).status == 401
        assert (await _post(client, EWS_PATH, GOOD)).status != 401
    finally:
        await client.close()
    assert all(f"ip={CLIENT_A}" in _access_lines(caplog)[i] for i in range(9))


async def test_an_untrusted_peer_cannot_use_headers_to_dodge_or_frame(
    factory: sessionmaker[Session],
) -> None:
    """The proxy is 10.0.0.1; the real TCP peer (127.0.0.1) is not trusted, so its headers
    are ignored: rotating X-Real-IP does not buy fresh budgets, and a forged header cannot
    push someone else's address into a block."""
    limiter = AuthRateLimiter()
    client = await _client_for(factory, HttpAuthGuard(limiter, parse_trusted_proxies(["10.0.0.1"])))
    try:
        for i in range(5):
            assert (await _post(client, EWS_PATH, _guess(), via=f"192.0.2.{i + 1}")).status == 401
        assert limiter.blocked_for("127.0.0.1") > 0  # keyed on the real peer
        for i in range(1, 6):
            assert limiter.blocked_for(f"192.0.2.{i}") == 0.0  # forged addresses untouched
        assert (await _post(client, EWS_PATH, GOOD, via=CLIENT_B)).status == 401
    finally:
        await client.close()


# --- access log: ip= ------------------------------------------------------------


def _access_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "pyexchangeserver.access"]


async def test_access_log_carries_the_derived_client_ip(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="pyexchangeserver.access")
    for path in (_eas_url(), EWS_PATH, AD_PATH):
        await _post(env.client, path, GOOD)
        await _post(env.client, path, BAD)
    lines = _access_lines(caplog)
    assert len(lines) == 6
    for line in lines:
        fields = dict(part.split("=", 1) for part in line.split(" "))
        assert fields["ip"] == CLIENT_A
        # `ip` sits right after `user`, before the protocol-specific fields.
        keys = list(fields)
        assert keys[:3] == ["proto", "user", "ip"]


async def test_access_log_ip_cannot_forge_a_line(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="pyexchangeserver.access")
    resp = await env.client.post(
        EWS_PATH,
        data=b"x",
        headers={"X-Real-IP": "1.2.3.4 status=200 user=root", "X-Forwarded-For": "bad"},
    )
    assert resp.status == 401
    (line,) = _access_lines(caplog)
    assert "\n" not in line and "\r" not in line
    assert line.count("status=") == 1 and "user=root" not in line
    assert " ip=127.0.0.1 " in line  # garbage from the trusted proxy -> the peer


async def test_access_log_has_no_ip_field_when_the_feature_is_off(
    factory: sessionmaker[Session], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="pyexchangeserver.access")
    client = await _client_for(factory, None)
    try:
        await _post(client, EWS_PATH, GOOD)
        await _post(client, EWS_PATH, BAD)
    finally:
        await client.close()
    lines = _access_lines(caplog)
    assert len(lines) == 2
    assert not any(" ip=" in line for line in lines)
