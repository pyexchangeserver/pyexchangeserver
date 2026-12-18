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

from pyexchangeserver.adminops import accounts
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
    WebTotp,
    app_passwords,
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


async def _statuses(
    factory: sessionmaker[Session], cache: AuthCache, *, new: str = NEW
) -> dict[str, int]:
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
            for label, password in (("old", OLD), ("new", new)):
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


def _smtp_login(
    factory: sessionmaker[Session], password: str = OLD, *, allowed: bool = True
) -> str:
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
    assert result.success is allowed
    if not allowed:
        assert result.auth_data is None
        return ""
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


def _enroll(factory: sessionmaker[Session]) -> tuple[int, str, str]:
    with session_scope(factory) as session:
        user = session.query(User).filter_by(primary_address=ALICE).one()
        session.add(WebTotp(user_id=user.id, secret="JBSWY3DPEHPK3PXP"))
        session.flush()
        return (
            user.id,
            app_passwords.issue(session, user, "Phone"),
            app_passwords.issue(session, user, "Laptop"),
        )


def test_only_enrolled_accounts_can_issue_a_bounded_set_of_device_passwords(
    factory: sessionmaker[Session],
) -> None:
    with session_scope(factory) as session:
        alice = session.query(User).filter_by(primary_address=ALICE).one()
        with pytest.raises(ValueError, match="two-step"):
            app_passwords.issue(session, alice, "Phone")
    user_id, phone, laptop = _enroll(factory)
    with session_scope(factory) as session:
        user = session.get_one(User, user_id)
        for label in (" ", "a\nb", "a" * (app_passwords.MAX_LABEL + 1)):
            with pytest.raises(ValueError, match="printable"):
                app_passwords.issue(session, user, label)
        issued = {phone, laptop}
        for n in range(2, app_passwords.MAX_PASSWORDS):
            issued.add(app_passwords.issue(session, user, f"Device {n}"))
        assert len(issued) == app_passwords.MAX_PASSWORDS
        with pytest.raises(ValueError, match="Revoke"):
            app_passwords.issue(session, user, "Extra")
        assert len(app_passwords.list_passwords(session, user_id)) == app_passwords.MAX_PASSWORDS


async def test_two_step_overrides_a_cached_password_and_each_device_can_be_revoked(
    factory: sessionmaker[Session],
) -> None:
    cache = AuthCache(ttl_seconds=3600)
    await _statuses(factory, cache)
    user_id, phone, laptop = _enroll(factory)
    for password in (phone, laptop):
        statuses = await _statuses(factory, cache, new=password)
        for protocol in ("eas", "ews", "autodiscover"):
            assert statuses[f"{protocol}-old"] == 401, statuses
            assert statuses[f"{protocol}-new"] not in (401, 500), statuses

    with session_scope(factory) as session:
        devices = {p.label: p.id for p in app_passwords.list_passwords(session, user_id)}
        other = session.query(User).filter_by(primary_address=BOB).one()
        assert not app_passwords.revoke(session, other.id, devices["Phone"])
        assert app_passwords.revoke(session, user_id, devices["Phone"])
    assert set((await _statuses(factory, cache, new=phone)).values()) == {401}
    with session_scope(factory) as session:
        assert authenticate(session, (ALICE, laptop), cache).id == user_id
        assert app_passwords.revoke(session, user_id, devices["Laptop"])
    assert set((await _statuses(factory, cache, new=laptop)).values()) == {401}


def test_smtp_rechecks_enrollment_and_revocation_on_an_open_connection(
    factory: sessionmaker[Session],
) -> None:
    old = _smtp_login(factory)
    user_id, phone, laptop = _enroll(factory)
    _smtp_login(factory, OLD, allowed=False)
    assert not sender_authorized(factory, old, ALICE)
    mobile = _smtp_login(factory, phone)
    desktop = _smtp_login(factory, laptop)
    assert sender_authorized(factory, mobile, ALICE)
    with session_scope(factory) as session:
        devices = {p.label: p.id for p in app_passwords.list_passwords(session, user_id)}
        assert app_passwords.revoke(session, user_id, devices["Phone"])
    _smtp_login(factory, phone, allowed=False)
    assert not sender_authorized(factory, mobile, ALICE)
    with pytest.raises(LookupError):
        submit_as(factory, mobile, MESSAGE, [BOB])
    assert sender_authorized(factory, desktop, ALICE)
    submit_as(factory, desktop, MESSAGE, [BOB])


@pytest.mark.parametrize("change", ["reset", "direct", "remove_two_step"])
def test_password_changes_and_removing_two_step_invalidate_all_app_passwords(
    factory: sessionmaker[Session], change: str
) -> None:
    user_id, phone, laptop = _enroll(factory)
    identity = _smtp_login(factory, laptop)
    with session_scope(factory) as session:
        user = session.get_one(User, user_id)
        if change == "reset":
            accounts.reset_password(session, user, hash_password(NEW))
        elif change == "direct":
            user.password_hash = hash_password(NEW)
        else:
            session.delete(session.get_one(WebTotp, user_id))
    assert not sender_authorized(factory, identity, ALICE)
    with session_scope(factory) as session:
        if change != "direct":
            assert app_passwords.list_passwords(session, user_id) == []
        for password in (phone, laptop):
            with pytest.raises(AuthError):
                authenticate(session, (ALICE, password), AuthCache())
        if change == "remove_two_step":
            assert authenticate(session, (ALICE, OLD), AuthCache()).id == user_id
