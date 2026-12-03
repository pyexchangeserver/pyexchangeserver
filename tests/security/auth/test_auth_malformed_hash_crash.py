"""A stored password hash argon2 cannot parse crashes the login path instead of
refusing it.

Attacker: anonymous internet client naming a login whose ``user.password_hash`` is empty or not an
argon2 string (a damaged row; the model's own column default is ``""``, and nothing in the server
writes one -- hence defence in depth, not a remote bug by itself).

Attack: ``security.verify_password`` catches only ``VerifyMismatchError``; an ``InvalidHashError``
from argon2 propagates out of ``eas.auth.authenticate`` as something that is not an ``AuthError``.
The EAS, EWS and Autodiscover handlers map only ``AuthError`` to the 401 challenge, so the client
gets a 500 and a logged traceback; the SMTP authenticator lets the exception reach aiosmtpd, which
answers ``500 Error: (InvalidHashError)``, naming the exception class on the wire. The limiter never
counts the attempt (it counts ``AuthError`` only). The web sign-in guards an empty hash
(``bool(candidate.password_hash)``) and catches argon2's own errors (``web.core.auth._verify``).
Catching argon2's own errors is not enough, though: a hash with a non-ASCII character raises a
``UnicodeEncodeError``, which crashed the web sign-in too (``tests/web/test_signin.py``).

Secure behaviour asserted: a login with an unusable stored hash (empty, not an argon2 hash, not
ASCII, or an argon2 header over a body that cannot be decoded) is refused exactly like a wrong
password -- HTTP 401 / SMTP AUTH failure -- and never crashes, whatever the password sent. Over the
wire SMTP says ``535 5.7.8``, both for AUTH PLAIN and AUTH LOGIN, and names no exception.

Also asserted, because the refusal must not be a new kind of answer: the refusal costs what a wrong
password costs (``password`` is checked against the dummy hash, so the time does not single the
account out); it counts as one failure of the source address in the limiter; and it is logged as the
server's own problem, at WARNING, with neither the stored hash nor the password in the line.

Controls (the fix changes what an unusable hash does, not what a usable one does): the correct
password still signs in on every front end, and again from the cache; a wrong password on a usable
hash is refused as before, is checked against the stored hash alone (no second check), logs nothing
from ``security`` and counts as one failure; a valid hash of another argon2 type is still usable;
``authenticate`` gives the unusable hash the error of a wrong password (``bad password``).
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
import ssl
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

import pytest
import pytest_asyncio
import trustme
from aiohttp.test_utils import TestClient, TestServer
from aiosmtpd.smtp import SMTP, Envelope, LoginPassword
from aiosmtpd.smtp import Session as SmtpSession
from argon2 import PasswordHasher, Type
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver import security
from pyexchangeserver.authlimit import AuthRateLimiter
from pyexchangeserver.autodiscover import add_autodiscover_routes
from pyexchangeserver.eas.auth import AuthCache, AuthError, authenticate
from pyexchangeserver.eas.query import EasQuery, build_base64_query
from pyexchangeserver.eas.transport import EAS_PATH, build_eas_app
from pyexchangeserver.ews.transport import EWS_PATH, add_ews_routes
from pyexchangeserver.httpguard import HttpAuthGuard, parse_trusted_proxies
from pyexchangeserver.smtp.auth import SmtpAuthenticator
from pyexchangeserver.smtp.inbound import InboundHandler
from pyexchangeserver.smtp.msa import MsaHandler, implicit_tls_smtp_factory
from pyexchangeserver.store import (
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

AD_PATH = "/autodiscover/autodiscover.xml"
PW = "correct-horse"
#: What is stored in place of a hash: empty (the column's default); text that is no hash at all; a
#: hash with a letter outside ASCII (argon2-cffi encodes the hash as ASCII); and argon2's own header
#: over a body that cannot be decoded (a damaged copy of a hash).
BAD_HASHES = {
    "empty": "",
    "not-argon2": "not-an-argon2-hash",
    "non-ascii": "$argon2id$v=19$m=65536,t=3,p=4$c29tZXNhbHQ$aGFzaGhhc2g\u00e9",
    "undecodable": "$argon2id$v=19$m=65536,t=3,p=4$!!!!$????",
}
#: The account with a usable hash (of ``PW``): what the controls sign in to.
GOOD = "good"
#: The source addresses of the attempts: BunkerWeb's view of an HTTP client, and an SMTP peer.
HTTP_ADDRESS = "203.0.113.9"
SMTP_ADDRESS = "198.51.100.7"
FRONT_ENDS = ["eas", "ews", "autodiscover", "smtp"]
#: What aiosmtpd answers to AUTH PLAIN / AUTH LOGIN credentials that are refused.
SMTP_REFUSED = "535 5.7.8 Authentication credentials invalid"

#: password -> HTTP status, or SMTP outcome ("refused" / "accepted"), for the damaged login
Attempt = Callable[[str], Awaitable[str]]

#: Argon2 is slow on purpose and every test seeds accounts: they share this one hash of ``PW``.
_PW_HASH = security.hash_password(PW)


def _eas_url() -> str:
    query = build_base64_query(
        EasQuery(command="FolderSync", device_id="D1", device_type="T", protocol_version="16.1")
    )
    return f"{EAS_PATH}?{quote(query, safe='')}"


def _refused(front_end: str) -> str:
    return "refused" if front_end == "smtp" else "401"


def _signed_in(front_end: str, outcome: str) -> bool:
    """Whether ``outcome`` is that of a login that got past the password check (the empty request
    that follows on the HTTP front ends is answered 200 or 400, never a server fault)."""
    if front_end == "smtp":
        return outcome == "accepted"
    assert int(outcome) < 500, f"{front_end}: the sign-in crashed ({outcome})"
    return outcome != "401"


@dataclass
class World:
    #: account (a key of ``BAD_HASHES``, or ``GOOD``) -> front end -> one sign-in attempt
    attempts: dict[str, dict[str, Attempt]]
    factory: sessionmaker[Session]
    limiter: AuthRateLimiter


@contextlib.asynccontextmanager
async def _serve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limiter: AuthRateLimiter
) -> AsyncIterator[World]:
    """One account per damaged hash and one with a usable hash, each reachable through all four
    front ends (EAS, EWS and Autodiscover over HTTP, the SMTP authenticator), behind ``limiter``."""
    monkeypatch.setattr(
        "pyexchangeserver.store.provisioning.hash_password", lambda _password: _PW_HASH
    )
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'badhash.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as db:
        for kind, damaged in {**BAD_HASHES, GOOD: None}.items():
            user = create_user(db, f"{kind}@example.com", PW)
            if damaged is not None:
                user.password_hash = damaged

    guard = HttpAuthGuard(limiter, parse_trusted_proxies(["127.0.0.1"]))
    app = build_eas_app(factory, guard=guard)
    add_autodiscover_routes(app, factory, guard=guard)
    add_ews_routes(app, factory, guard=guard)
    client = TestClient(TestServer(app))
    await client.start_server()
    authenticator = SmtpAuthenticator(factory, limiter=limiter)

    def http_attempt(path: str, login: str) -> Attempt:
        async def attempt(password: str) -> str:
            token = base64.b64encode(f"{login}:{password}".encode()).decode()
            headers = {"Authorization": f"Basic {token}", "X-Real-IP": HTTP_ADDRESS}
            response = await client.post(path, data=b"", headers=headers)
            await response.read()
            return str(response.status)

        return attempt

    def smtp_attempt(login: str) -> Attempt:
        async def attempt(password: str) -> str:
            loop = asyncio.new_event_loop()
            session = SmtpSession(loop)
            loop.close()
            setattr(session, "peer", (SMTP_ADDRESS, 4242))  # noqa: B010 - real peers are tuples
            result = authenticator(
                SMTP(InboundHandler(factory)),
                session,
                Envelope(),
                "PLAIN",
                LoginPassword(login.encode(), password.encode()),
            )
            return "accepted" if result.success else "refused"

        return attempt

    try:
        yield World(
            attempts={
                kind: {
                    "eas": http_attempt(_eas_url(), f"{kind}@example.com"),
                    "ews": http_attempt(EWS_PATH, f"{kind}@example.com"),
                    "autodiscover": http_attempt(AD_PATH, f"{kind}@example.com"),
                    "smtp": smtp_attempt(f"{kind}@example.com"),
                }
                for kind in [*BAD_HASHES, GOOD]
            },
            factory=factory,
            limiter=limiter,
        )
    finally:
        await client.close()


@pytest_asyncio.fixture
async def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    async with _serve(tmp_path, monkeypatch, AuthRateLimiter()) as served:
        yield served


@pytest_asyncio.fixture
async def one_strike(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    """The same world behind a limiter that blocks an address at its first failure."""
    async with _serve(tmp_path, monkeypatch, AuthRateLimiter(threshold=1)) as served:
        yield served


@pytest.fixture
def attempts(world: World) -> dict[str, dict[str, Attempt]]:
    return world.attempts


@pytest.mark.parametrize("front_end", FRONT_ENDS)
@pytest.mark.parametrize("kind", list(BAD_HASHES))
async def test_an_unusable_stored_hash_is_a_refused_login_not_a_crash(
    attempts: dict[str, dict[str, Attempt]], front_end: str, kind: str
) -> None:
    attempt = attempts[kind][front_end]
    expected = "refused" if front_end == "smtp" else "401"
    for password in ("guess", ""):
        try:
            outcome = await attempt(password)
        except Exception as exc:  # the SMTP authenticator lets argon2's error escape
            pytest.fail(
                f"{front_end}: login with a {kind} stored hash crashed with {type(exc).__name__}"
                " instead of being refused"
            )
        assert outcome == expected, (
            f"{front_end}: login with a {kind} stored hash answered {outcome!r}; a refusal "
            f"({expected}) is the only safe answer (500 = unhandled argon2 error)"
        )


# -- what the refusal looks like and costs -----------------------------------------------------


@contextlib.asynccontextmanager
async def _submission(
    factory: sessionmaker[Session],
) -> AsyncIterator[Callable[[list[bytes]], Awaitable[list[str]]]]:
    """The submission listener on its own port, TLS from the first byte (the 465 role), over
    ``factory``: ``dialog(lines)`` sends each line after the greeting and EHLO and returns the one
    reply line to each."""
    ca = trustme.CA()
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ca.issue_cert("localhost", "127.0.0.1").configure_cert(server_ctx)
    client_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ca.configure_trust(client_ctx)
    handler = MsaHandler(factory, limiter=AuthRateLimiter())
    server = await asyncio.get_running_loop().create_server(
        implicit_tls_smtp_factory(handler), host="127.0.0.1", port=0, ssl=server_ctx
    )
    port = server.sockets[0].getsockname()[1]

    async def dialog(lines: list[bytes]) -> list[str]:
        reader, writer = await asyncio.open_connection(
            "127.0.0.1", port, ssl=client_ctx, server_hostname="localhost"
        )
        try:
            await reader.readline()  # 220
            writer.write(b"EHLO test\r\n")
            await writer.drain()
            while not (await reader.readline()).startswith(b"250 "):
                pass
            replies = []
            for line in lines:
                writer.write(line + b"\r\n")
                await writer.drain()
                replies.append((await reader.readline()).decode().strip())
            return replies
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    try:
        yield dialog
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.parametrize("mechanism", ["PLAIN", "LOGIN"])
@pytest.mark.parametrize("kind", [*BAD_HASHES, "wrong-password"])
async def test_smtp_refuses_an_unusable_hash_on_the_wire_without_naming_an_exception(
    world: World, mechanism: str, kind: str
) -> None:
    """The finding's own symptom: ``500 Error: (InvalidHashError)`` instead of ``535``."""
    login = f"{GOOD if kind == 'wrong-password' else kind}@example.com".encode()
    password = b"not-the-password" if kind == "wrong-password" else PW.encode()
    if mechanism == "PLAIN":
        lines = [b"AUTH PLAIN " + base64.b64encode(b"\0" + login + b"\0" + password)]
    else:
        lines = [b"AUTH LOGIN", base64.b64encode(login), base64.b64encode(password)]

    async with _submission(world.factory) as dialog:
        reply = (await dialog(lines))[-1]

    assert reply == SMTP_REFUSED, (
        f"AUTH {mechanism} with a {kind} stored hash was answered {reply!r}"
    )


class Checks:
    """The argon2 verifications that ran (``PasswordHasher.verify``, below every call site): the
    hash each one was made against."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.hashes: list[str] = []
        real = PasswordHasher.verify

        def recording_verify(
            hasher: PasswordHasher, hash: str | bytes, password: str | bytes
        ) -> bool:
            self.hashes.append(str(hash))
            return real(hasher, hash, password)

        monkeypatch.setattr(PasswordHasher, "verify", recording_verify)


@pytest.mark.parametrize("kind", list(BAD_HASHES))
def test_an_unusable_hash_costs_one_check_against_the_dummy_hash(
    kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # (made before the checks are recorded: making it is not under test)
    dummy = security.dummy_hash()
    checks = Checks(monkeypatch)

    assert security.verify_password(BAD_HASHES[kind], "guess") is False

    assert checks.hashes.count(dummy) == 1, "no argon2 check was paid: the refusal is too fast"
    assert checks.hashes[-1] == dummy
    assert set(checks.hashes) <= {dummy, BAD_HASHES[kind]}


@pytest.mark.parametrize("kind", list(BAD_HASHES))
async def test_authenticate_refuses_an_unusable_hash_as_a_bad_password_after_a_dummy_check(
    world: World, kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    dummy = security.dummy_hash()
    checks = Checks(monkeypatch)

    with pytest.raises(AuthError) as refused, session_scope(world.factory) as db:
        authenticate(db, (f"{kind}@example.com", "guess"), AuthCache())

    assert str(refused.value) == "bad password"
    assert checks.hashes.count(dummy) == 1 and checks.hashes[-1] == dummy


@pytest.mark.parametrize("front_end", FRONT_ENDS)
@pytest.mark.parametrize("kind", [*BAD_HASHES, GOOD])
async def test_an_unusable_hash_counts_as_a_failure_of_the_address_like_a_wrong_password(
    one_strike: World, front_end: str, kind: str
) -> None:
    """``kind`` GOOD sends a wrong password to the usable hash: the reference."""
    address = SMTP_ADDRESS if front_end == "smtp" else HTTP_ADDRESS
    assert one_strike.limiter.blocked_for(address) == 0

    await one_strike.attempts[kind][front_end]("not-the-password")

    assert one_strike.limiter.blocked_for(address) > 0, (
        f"{front_end}: a refused login with a {kind} stored hash was not counted as a failure"
    )


@pytest.mark.parametrize("front_end", ["eas", "smtp"])
@pytest.mark.parametrize("kind", list(BAD_HASHES))
async def test_an_unusable_hash_is_logged_without_the_hash_or_the_password(
    world: World, caplog: pytest.LogCaptureFixture, front_end: str, kind: str
) -> None:
    caplog.set_level(logging.INFO, logger="pyexchangeserver.security")
    secret = "a-password-nobody-should-log"

    await world.attempts[kind][front_end](secret)

    lines = [r for r in caplog.records if r.name == "pyexchangeserver.security"]
    assert [r.levelno for r in lines] == [logging.WARNING], "one warning per refused login"
    text = lines[0].getMessage() + (lines[0].exc_text or "") + repr(lines[0].args)
    assert lines[0].exc_info is None, "the exception (it holds the hash) is not attached"
    assert secret not in text
    stored = BAD_HASHES[kind]
    assert not stored or stored not in text  # (the empty text is in every text)


# -- controls: a usable hash behaves exactly as before -----------------------------------------


@pytest.mark.parametrize("front_end", FRONT_ENDS)
async def test_the_correct_password_still_signs_in(
    attempts: dict[str, dict[str, Attempt]], front_end: str
) -> None:
    attempt = attempts[GOOD][front_end]
    assert _signed_in(front_end, await attempt(PW))
    assert _signed_in(front_end, await attempt(PW))  # and again, from the cache


@pytest.mark.parametrize("front_end", FRONT_ENDS)
async def test_a_wrong_password_on_a_usable_hash_is_still_refused(
    attempts: dict[str, dict[str, Attempt]], front_end: str
) -> None:
    attempt = attempts[GOOD][front_end]
    for password in ("wrong", ""):
        assert await attempt(password) == _refused(front_end)
    assert _signed_in(front_end, await attempt(PW))  # the failures did not lock it out


@pytest.mark.parametrize("front_end", ["eas", "smtp"])
async def test_a_wrong_password_on_a_usable_hash_logs_nothing_from_security(
    world: World, caplog: pytest.LogCaptureFixture, front_end: str
) -> None:
    caplog.set_level(logging.DEBUG, logger="pyexchangeserver.security")

    await world.attempts[GOOD][front_end]("wrong")

    assert [r for r in caplog.records if r.name == "pyexchangeserver.security"] == []


def test_a_wrong_password_on_a_usable_hash_is_checked_against_the_stored_hash_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    security.dummy_hash()
    checks = Checks(monkeypatch)

    assert security.verify_password(_PW_HASH, "wrong") is False
    assert security.verify_password(_PW_HASH, PW) is True

    assert checks.hashes == [_PW_HASH, _PW_HASH]


def test_a_valid_hash_of_another_argon2_type_is_still_usable() -> None:
    """The hasher picks the type from the hash's own header; refusing all but argon2id would lock
    out an account whose hash was made by another tool."""
    other = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1, type=Type.I).hash(PW)

    assert other.startswith("$argon2i$")
    assert security.verify_password(other, PW) is True
    assert security.verify_password(other, "wrong") is False
