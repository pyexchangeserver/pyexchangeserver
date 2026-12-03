"""Do the verified-credential caches let an old password, or a disabled account, keep
working? EAS, EWS and Autodiscover authenticate every request through ``eas.auth.authenticate`` (the
user is read each time and a cache entry counts only for the stored hash it was made against);
SMTP authenticates once per connection, so its per-message gates must look again."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import quote

import pytest
from aiohttp.test_utils import TestClient, TestServer
from aiosmtpd.smtp import SMTP, Envelope, LoginPassword
from aiosmtpd.smtp import Session as SmtpSession
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.autodiscover.pox import add_autodiscover_routes
from pyexchangeserver.eas.auth import AuthCache, AuthError, authenticate
from pyexchangeserver.eas.query import EasQuery, build_base64_query
from pyexchangeserver.eas.transport import EAS_PATH, build_eas_app
from pyexchangeserver.ews.transport import EWS_PATH, build_ews_app
from pyexchangeserver.security import hash_password
from pyexchangeserver.smtp.auth import (
    SmtpAuthenticator,
    authenticated_identity,
    sender_authorized,
    submit_as,
)
from pyexchangeserver.smtp.inbound import InboundHandler
from pyexchangeserver.store import (
    User,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

ALICE = "alice@example.invalid"
BOB = "bob@example.invalid"
OLD = "the old password of alice"
NEW = "the new password of alice"
MESSAGE = b"From: alice@example.invalid\r\nTo: bob@example.invalid\r\nSubject: hi\r\n\r\nhello\r\n"


@pytest.fixture
def factory(tmp_path: Path) -> Iterator[sessionmaker[Session]]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'caches.db'}")
    init_schema(engine)
    made = create_session_factory(engine)
    with session_scope(made) as session:
        create_user(session, ALICE, OLD)
        create_user(session, BOB, "bob has a password")
    yield made
    engine.dispose()


def _change_password(factory: sessionmaker[Session], new: str) -> None:
    with session_scope(factory) as session:
        user = session.query(User).filter_by(primary_address=ALICE).one()
        user.password_hash = hash_password(new)


def _set_active(factory: sessionmaker[Session], active: bool) -> None:
    with session_scope(factory) as session:
        user = session.query(User).filter_by(primary_address=ALICE).one()
        user.is_active = active


def _basic(password: str, user: str = ALICE) -> dict[str, str]:
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()}


# ---------------------------------------------------------------------------------------------
# The shared check (EAS, EWS, Autodiscover, SMTP AUTH)
# ---------------------------------------------------------------------------------------------


def test_a_cached_password_stops_working_the_moment_it_is_changed(
    factory: sessionmaker[Session],
) -> None:
    cache = AuthCache(ttl_seconds=3600)
    with session_scope(factory) as session:
        authenticate(session, (ALICE, OLD), cache, now=0.0)
        authenticate(session, (ALICE, OLD), cache, now=1.0)  # served from the cache
    _change_password(factory, NEW)
    with session_scope(factory) as session:
        with pytest.raises(AuthError):
            authenticate(session, (ALICE, OLD), cache, now=2.0)  # an hour of TTL left: refused
        authenticate(session, (ALICE, NEW), cache, now=3.0)


def test_a_cached_login_stops_working_the_moment_the_account_is_disabled(
    factory: sessionmaker[Session],
) -> None:
    cache = AuthCache(ttl_seconds=3600)
    with session_scope(factory) as session:
        authenticate(session, (ALICE, OLD), cache, now=0.0)
    _set_active(factory, False)
    with session_scope(factory) as session, pytest.raises(AuthError):
        authenticate(session, (ALICE, OLD), cache, now=1.0)
    _set_active(factory, True)
    with session_scope(factory) as session:
        authenticate(session, (ALICE, OLD), cache, now=2.0)


# ---------------------------------------------------------------------------------------------
# The HTTP protocols: the next request after the change is refused
# ---------------------------------------------------------------------------------------------


def _eas_url() -> str:
    query = build_base64_query(
        EasQuery(command="FolderSync", device_id="D1", device_type="T", protocol_version="16.1")
    )
    return f"{EAS_PATH}?{quote(query, safe='')}"


async def _statuses(factory: sessionmaker[Session], cache: AuthCache) -> dict[str, int]:
    eas_app = build_eas_app(factory, auth_cache=cache)
    ews_app = build_ews_app(factory, auth_cache=cache)
    from aiohttp import web

    auto_app = web.Application()
    add_autodiscover_routes(auto_app, factory, auth_cache=cache)
    paths = {"eas": (eas_app, _eas_url()), "ews": (ews_app, EWS_PATH)}
    paths["autodiscover"] = (auto_app, "/autodiscover/autodiscover.xml")
    out: dict[str, int] = {}
    for name, (app, path) in paths.items():
        async with TestClient(TestServer(app)) as client:
            for label, password in (("old", OLD), ("new", NEW)):
                response = await client.post(path, data=b"x", headers=_basic(password))
                await response.read()
                out[f"{name}-{label}"] = response.status
    return out


async def test_eas_ews_and_autodiscover_refuse_the_old_password_at_once(
    factory: sessionmaker[Session],
) -> None:
    cache = AuthCache(ttl_seconds=3600)
    before = await _statuses(factory, cache)  # the old password is good and now cached
    assert all(before[f"{n}-old"] != 401 for n in ("eas", "ews", "autodiscover")), before
    _change_password(factory, NEW)
    after = await _statuses(factory, cache)
    for protocol in ("eas", "ews", "autodiscover"):
        assert after[f"{protocol}-old"] == 401, (protocol, after)
        assert after[f"{protocol}-new"] != 401, (protocol, after)


async def test_eas_ews_and_autodiscover_refuse_a_disabled_account_at_once(
    factory: sessionmaker[Session],
) -> None:
    cache = AuthCache(ttl_seconds=3600)
    await _statuses(factory, cache)
    _set_active(factory, False)
    after = await _statuses(factory, cache)
    for protocol in ("eas", "ews", "autodiscover"):
        assert after[f"{protocol}-old"] == 401 and after[f"{protocol}-new"] == 401, protocol


# ---------------------------------------------------------------------------------------------
# SMTP: an authenticated connection is judged again for every message
# ---------------------------------------------------------------------------------------------


def _smtp_login(factory: sessionmaker[Session], password: str = OLD) -> str:
    loop = asyncio.new_event_loop()
    session = SmtpSession(loop)
    loop.close()
    setattr(session, "peer", ("203.0.113.5", 4242))  # noqa: B010
    result = SmtpAuthenticator(factory)(
        SMTP(InboundHandler(factory)),
        session,
        Envelope(),
        "LOGIN",
        LoginPassword(ALICE.encode(), password.encode()),
    )
    assert result.success
    identity = result.auth_data
    assert isinstance(identity, str)
    return identity


def test_a_new_smtp_login_with_the_old_password_or_a_disabled_account_fails(
    factory: sessionmaker[Session],
) -> None:
    _change_password(factory, NEW)
    loop = asyncio.new_event_loop()
    session = SmtpSession(loop)
    loop.close()
    setattr(session, "peer", ("203.0.113.5", 4242))  # noqa: B010
    result = SmtpAuthenticator(factory)(
        SMTP(InboundHandler(factory)),
        session,
        Envelope(),
        "LOGIN",
        LoginPassword(ALICE.encode(), OLD.encode()),
    )
    assert not result.success


def test_an_open_smtp_connection_loses_its_right_to_send_when_the_account_is_disabled(
    factory: sessionmaker[Session],
) -> None:
    identity = _smtp_login(factory)
    assert sender_authorized(factory, identity, ALICE)
    submit_as(factory, identity, MESSAGE, [BOB])  # allowed
    _set_active(factory, False)
    assert not sender_authorized(factory, identity, ALICE)
    with pytest.raises(LookupError):
        submit_as(factory, identity, MESSAGE, [BOB])
    _set_active(factory, True)
    assert sender_authorized(factory, identity, ALICE)  # enabling it again restores it


def test_an_open_smtp_connection_loses_its_right_to_send_when_the_password_changes(
    factory: sessionmaker[Session],
) -> None:
    """The connection was authenticated with the password that has just been replaced (the thief's
    connection): it ends at its next message, not when it happens to close."""
    identity = _smtp_login(factory)
    assert sender_authorized(factory, identity, ALICE)
    _change_password(factory, NEW)
    assert not sender_authorized(factory, identity, ALICE)
    with pytest.raises(LookupError):
        submit_as(factory, identity, MESSAGE, [BOB])
    # a fresh connection with the new password is fine
    assert sender_authorized(factory, _smtp_login(factory, NEW), ALICE)


def test_a_plain_identity_without_a_password_stamp_is_judged_on_the_account_alone(
    factory: sessionmaker[Session],
) -> None:
    assert sender_authorized(factory, ALICE, ALICE)
    _change_password(factory, NEW)
    assert sender_authorized(factory, ALICE, ALICE)  # no stamp to compare: still allowed
    _set_active(factory, False)
    assert not sender_authorized(factory, ALICE, ALICE)


def test_the_authenticated_identity_is_still_the_primary_address_string() -> None:
    from pyexchangeserver.smtp.auth import SubmitterIdentity

    identity = SubmitterIdentity(ALICE, "ab" * 16)
    assert identity == ALICE and isinstance(identity, str)

    loop = asyncio.new_event_loop()
    session = SmtpSession(loop)
    loop.close()
    session.auth_data = identity
    assert authenticated_identity(session) == ALICE
