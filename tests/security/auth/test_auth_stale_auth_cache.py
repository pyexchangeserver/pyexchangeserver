"""After ``pyexchange-admin set-password`` the OLD password keeps working for
minutes.

Attacker: anyone who knows the old password (the very reason an owner rotates one) and presents it
to EAS, EWS, Autodiscover or SMTP AUTH in the minutes after the rotation.

Attack: ``eas.auth.authenticate`` loads the user (fresh hash) but then consults the in-process
``AuthCache`` BEFORE ``verify_password``: a cached ``(username, sha256(old password))`` entry
returns the user whatever ``user.password_hash`` now says. ``set-password`` runs in a separate
process and cannot clear that memory, so the entry lives out its TTL (300 s) after the last real
verification. The web sign-in deliberately avoids the cache for exactly this reason
(``web.core.auth``).

Secure behaviour asserted: once the password has been changed, the old one is refused on every
front-end at the very next request, and the new one is accepted.

The controls after it hold what the fix must keep: a repeat login with an unchanged password is
still answered from the cache without a new check, an entry still expires at its TTL, the cache
stays bounded and keeps neither the password nor the stored hash, and a switched-off account is
still refused at once. And what the fix adds beyond ``set-password``: a damaged stored hash ends
a cached login too, and a check that straddles the change cannot leave an entry for the new hash.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from urllib.parse import quote

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from aiosmtpd.smtp import SMTP, Envelope, LoginPassword
from aiosmtpd.smtp import Session as SmtpSession
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.admin.cli import main as admin_main
from pyexchangeserver.autodiscover import add_autodiscover_routes
from pyexchangeserver.eas import auth as eas_auth
from pyexchangeserver.eas.auth import AuthCache, AuthError, authenticate
from pyexchangeserver.eas.query import EasQuery, build_base64_query
from pyexchangeserver.eas.transport import EAS_PATH, build_eas_app
from pyexchangeserver.ews.transport import EWS_PATH, add_ews_routes
from pyexchangeserver.smtp.auth import SmtpAuthenticator
from pyexchangeserver.smtp.inbound import InboundHandler
from pyexchangeserver.store import (
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
    user_by_address,
)

ALICE = "alice@example.com"
OLD = "old-password-the-attacker-knows"
NEW = "brand-new-password"
AD_PATH = "/autodiscover/autodiscover.xml"

#: password -> was it accepted
Login = Callable[[str], Awaitable[bool]]


def _eas_url() -> str:
    query = build_base64_query(
        EasQuery(command="FolderSync", device_id="D1", device_type="T", protocol_version="16.1")
    )
    return f"{EAS_PATH}?{quote(query, safe='')}"


@pytest_asyncio.fixture
async def logins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[dict[str, Login]]:
    url = f"sqlite+pysqlite:///{tmp_path / 'stale.db'}"
    engine = create_db_engine(url)
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as db:
        create_user(db, "alice@example.com", OLD)
    monkeypatch.setenv("PYEXCHANGE_DATABASE_URL", url)  # what the admin CLI process would read

    app = build_eas_app(factory)
    add_autodiscover_routes(app, factory)
    add_ews_routes(app, factory)
    client = TestClient(TestServer(app))
    await client.start_server()

    def http_login(path: str) -> Login:
        async def login(password: str) -> bool:
            token = base64.b64encode(f"alice@example.com:{password}".encode()).decode()
            response = await client.post(
                path, data=b"", headers={"Authorization": f"Basic {token}"}
            )
            await response.read()
            return response.status != 401  # past the challenge: the credentials were accepted

        return login

    authenticator = SmtpAuthenticator(factory)

    async def smtp_login(password: str) -> bool:
        loop = asyncio.new_event_loop()
        session = SmtpSession(loop)
        loop.close()
        setattr(session, "peer", ("198.51.100.7", 4242))  # noqa: B010 - real peers are tuples
        result = authenticator(
            SMTP(InboundHandler(factory)),
            session,
            Envelope(),
            "PLAIN",
            LoginPassword(b"alice@example.com", password.encode()),
        )
        return bool(result.success)

    try:
        yield {
            "eas": http_login(_eas_url()),
            "ews": http_login(EWS_PATH),
            "autodiscover": http_login(AD_PATH),
            "smtp": smtp_login,
        }
    finally:
        await client.close()


@pytest.mark.parametrize("front_end", ["eas", "ews", "autodiscover", "smtp"])
async def test_the_old_password_is_refused_right_after_set_password(
    logins: dict[str, Login], front_end: str
) -> None:
    login = logins[front_end]
    assert await login(OLD), "setup: the old password is the right one before the change"

    # The owner rotates the password from the shell: another process, so the server's memory is
    # untouched.
    assert admin_main(["set-password", "alice@example.com", "--password", NEW]) == 0

    assert await login(NEW), f"{front_end}: the new password must work straight away"
    assert not await login(OLD), (
        f"{front_end}: the OLD password is still accepted right after set-password changed the "
        "stored hash -- the in-process verified-credential cache answers before the hash is "
        "looked at"
    )


# -- controls: what the fix keeps, and what it adds beyond set-password ----------------------------


@pytest.fixture
def argon_calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Spy on the password check every front-end's ``authenticate`` goes through."""
    calls: list[str] = []
    real = eas_auth.verify_password

    def spy(password_hash: str, password: str) -> bool:
        calls.append(password)
        return real(password_hash, password)

    monkeypatch.setattr(eas_auth, "verify_password", spy)
    return calls


@pytest.fixture
def factory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> sessionmaker[Session]:
    url = f"sqlite+pysqlite:///{tmp_path / 'controls.db'}"
    engine = create_db_engine(url)
    init_schema(engine)
    f = create_session_factory(engine)
    with session_scope(f) as db:
        create_user(db, ALICE, OLD)
    monkeypatch.setenv("PYEXCHANGE_DATABASE_URL", url)  # what the admin CLI process would read
    return f


def _login(
    factory: sessionmaker[Session], cache: AuthCache, password: str, *, now: float | None = None
) -> None:
    with session_scope(factory) as db:
        authenticate(db, (ALICE, password), cache, now=now)


def _change_alice(factory: sessionmaker[Session], **fields: object) -> None:
    with session_scope(factory) as db:
        user = user_by_address(db, ALICE)
        assert user is not None
        for name, value in fields.items():
            setattr(user, name, value)


def _stored_hash(factory: sessionmaker[Session]) -> str:
    with session_scope(factory) as db:
        user = user_by_address(db, ALICE)
        assert user is not None
        return user.password_hash


@pytest.mark.parametrize("front_end", ["eas", "ews", "autodiscover", "smtp"])
async def test_a_repeat_login_with_an_unchanged_password_is_still_served_from_the_cache(
    logins: dict[str, Login], argon_calls: list[str], front_end: str
) -> None:
    for _ in range(4):
        assert await logins[front_end](OLD)
    assert argon_calls == [OLD], f"{front_end}: only the first login may run a password check"


def test_an_entry_still_expires_at_its_ttl(
    factory: sessionmaker[Session], argon_calls: list[str]
) -> None:
    cache = AuthCache(ttl_seconds=10.0)
    _login(factory, cache, OLD, now=100.0)  # checked, and kept until 110
    _login(factory, cache, OLD, now=109.0)  # served from the cache; a hit does not extend it
    assert argon_calls == [OLD]
    _login(factory, cache, OLD, now=111.0)  # past the TTL: checked again
    assert argon_calls == [OLD, OLD]


def test_the_cache_stays_within_its_bound() -> None:
    cache = AuthCache(max_entries=3, ttl_seconds=60.0)
    users = [f"user{n}@example.com" for n in range(5)]
    for user in users:
        cache.store(user, OLD, now=0.0, password_hash="a-stored-hash")
    kept = [cache.check(user, OLD, now=1.0, password_hash="a-stored-hash") for user in users]
    assert kept == [False, False, True, True, True]  # the two oldest made room for the rest


def test_the_cache_keeps_neither_the_password_nor_the_stored_hash(
    factory: sessionmaker[Session],
) -> None:
    cache = AuthCache()
    _login(factory, cache, OLD)
    held = repr(vars(cache))
    assert ALICE in held, "setup: the login must have left an entry"
    assert OLD not in held
    assert _stored_hash(factory) not in held


def test_a_switched_off_account_is_refused_at_once_even_with_a_cached_login(
    factory: sessionmaker[Session],
) -> None:
    cache = AuthCache()
    _login(factory, cache, OLD)
    _change_alice(factory, is_active=False)
    with pytest.raises(AuthError):
        _login(factory, cache, OLD)
    _change_alice(factory, is_active=True)
    _login(factory, cache, OLD)  # the password never changed: welcome back


@pytest.mark.parametrize("damaged", ["", "not-an-argon2-hash"])
def test_a_cached_login_is_refused_once_the_stored_hash_is_damaged(
    factory: sessionmaker[Session], damaged: str
) -> None:
    cache = AuthCache()
    _login(factory, cache, OLD)
    _change_alice(factory, password_hash=damaged)
    with pytest.raises(AuthError):
        _login(factory, cache, OLD)


def test_a_password_set_again_to_the_same_value_is_checked_once_against_the_new_hash(
    factory: sessionmaker[Session], argon_calls: list[str]
) -> None:
    cache = AuthCache()
    _login(factory, cache, OLD)
    assert admin_main(["set-password", ALICE, "--password", OLD]) == 0  # a new salt, a new hash
    _login(factory, cache, OLD)  # accepted on the strength of a check against the new hash...
    _login(factory, cache, OLD)  # ...which is cached in turn
    assert argon_calls == [OLD, OLD]


def test_a_check_that_straddles_set_password_leaves_no_entry_for_the_new_hash(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A login that read the old hash and is still being checked when the password changes is
    answered as of when it began (accepted). The entry it leaves must be for the hash it checked,
    not for the one stored by the time it finishes, or the old password would work on."""
    cache = AuthCache()
    real = eas_auth.verify_password
    changed = False

    def check_then_change(password_hash: str, password: str) -> bool:
        nonlocal changed
        result = real(password_hash, password)
        if not changed:
            changed = True  # during the first check only
            assert admin_main(["set-password", ALICE, "--password", NEW]) == 0
        return result

    monkeypatch.setattr(eas_auth, "verify_password", check_then_change)
    _login(factory, cache, OLD)  # began before the change
    with pytest.raises(AuthError):
        _login(factory, cache, OLD)
    _login(factory, cache, NEW)
