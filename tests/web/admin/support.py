"""Helpers of the admin web tests: an admin with two-step, a browser signed in as one, the
elevation done the way a browser does it, and the clock moved by editing the window columns."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from aiohttp import ClientSession
from sqlalchemy import select

from pyexchangeserver.adminops import roles
from pyexchangeserver.store import User, WebSession, session_scope
from pyexchangeserver.store.models import AdminAudit, MailDomain

from ..harness import ORIGIN, PASSWORD, TotpSetup, WebHarness, WebUser, add_totp

ADDRESS = "admin@example.invalid"


@dataclass
class Admin:
    harness: WebHarness
    user: WebUser
    totp: TotpSetup
    browser: ClientSession
    id_hash: str
    _recovery: list[str] = field(default_factory=list)

    def code(self) -> str:
        """A code that is good once: the next unused recovery code."""
        if not self._recovery:
            self._recovery = list(self.totp.recovery_codes)
        return self._recovery.pop(0)


def grant(harness: WebHarness, user: WebUser) -> None:
    with session_scope(harness.factory) as session:
        row = session.get(User, user.user_id)
        assert row is not None
        roles.grant_admin(session, row, strict=False)


def session_id(harness: WebHarness, user: WebUser, *, nth: int = 0) -> str:
    with session_scope(harness.factory) as session:
        rows = session.scalars(
            select(WebSession.id_hash)
            .where(WebSession.user_id == user.user_id)
            .order_by(WebSession.created_at, WebSession.id_hash)
        ).all()
        return rows[nth]


def browser_for(harness: WebHarness, user: WebUser, *, user_agent: str = "") -> ClientSession:
    return harness.browser(user, user_agent=user_agent)


async def make_admin(
    make_web: Any, *, address: str = ADDRESS, two_step: bool = True, **kwargs: Any
) -> Admin:
    harness: WebHarness = await make_web(signed_in=False, **kwargs)
    user = harness.add_user(address)
    totp = add_totp(harness.factory, user) if two_step else TotpSetup("", [])
    grant(harness, user)
    browser = harness.browser(user)
    return Admin(harness, user, totp, browser, session_id(harness, user))


def set_window(
    harness: WebHarness,
    id_hash: str,
    *,
    idle: timedelta | None = None,
    absolute: timedelta | None = None,
    sudo: timedelta | None = None,
    clear: bool = False,
) -> None:
    """Set the window columns to ``now + delta`` (negative: already over)."""
    now = datetime.now(UTC)
    with session_scope(harness.factory) as session:
        row = session.get(WebSession, id_hash)
        assert row is not None
        if clear:
            row.admin_until = row.admin_absolute_until = row.sudo_until = None
        if idle is not None:
            row.admin_until = now + idle
        if absolute is not None:
            row.admin_absolute_until = now + absolute
        if sudo is not None:
            row.sudo_until = now + sudo


def open_window(harness: WebHarness, id_hash: str) -> None:
    """An elevation as a successful one leaves it, without paying for argon2."""
    set_window(
        harness,
        id_hash,
        idle=timedelta(minutes=30),
        absolute=timedelta(hours=8),
        sudo=timedelta(minutes=5),
    )


def window(harness: WebHarness, id_hash: str) -> WebSession:
    with session_scope(harness.factory) as session:
        row = session.get(WebSession, id_hash)
        assert row is not None
        session.expunge(row)
        return row


def audit_rows(harness: WebHarness, *, setup: bool = False) -> list[AdminAudit]:
    """The audit rows, less the grant that made the test's admin (unless ``setup``)."""
    with session_scope(harness.factory) as session:
        rows = list(session.scalars(select(AdminAudit).order_by(AdminAudit.id)))
        session.expunge_all()
        return [r for r in rows if setup or r.action != "admin-grant"]


async def post(
    browser: ClientSession,
    path: str,
    data: dict[str, str] | None = None,
    *,
    token: str,
    headers: dict[str, str] | None = None,
    origin: str | None = ORIGIN,
):  # noqa: ANN201 - aiohttp's ClientResponse
    """A POST as the page's own script sends it: Origin and the CSRF token in the header."""
    sent = {"X-CSRF-Token": token, **(headers or {})}
    if origin is not None:
        sent["Origin"] = origin
    return await browser.post(path, data=data or {}, headers=sent, allow_redirects=False)


async def elevate(
    admin: Admin,
    *,
    password: str = PASSWORD,
    code: str | None = None,
    next_value: str | None = None,
    headers: dict[str, str] | None = None,
):  # noqa: ANN201 - aiohttp's ClientResponse
    token = await admin.harness.csrf_token(admin.browser)
    data = {"password": password, "code": code if code is not None else admin.code()}
    if next_value is not None:
        data["next"] = next_value
    response = await post(admin.browser, "/admin/elevate", data, token=token, headers=headers)
    _follow_rotation(admin)
    return response


def _follow_rotation(admin: Admin) -> None:
    """A good elevation or step-up moves the session to a new id: follow the cookie."""
    from pyexchangeserver.web.core.sessions import id_hash_of_cookie

    for cookie in admin.browser.cookie_jar:
        found = id_hash_of_cookie(cookie.value)
        if cookie.key.endswith("pyxweb") and found is not None:
            admin.id_hash = found


def add_domain(harness: WebHarness, name: str = "example.invalid") -> None:
    """A ``mail_domain`` row: the web creates accounts only in domains the server handles."""
    with session_scope(harness.factory) as session:
        session.add(MailDomain(name=name))


async def make_ready_admin(make_web: Any, *, sudo: bool = True, **kwargs: Any) -> Admin:
    """An admin whose elevation is open (and, unless ``sudo=False``, the step-up too), in a server
    whose mail domain is ``example.invalid``."""
    admin = await make_admin(make_web, **kwargs)
    add_domain(admin.harness)
    open_window(admin.harness, admin.id_hash)
    if not sudo:
        with session_scope(admin.harness.factory) as session:
            row = session.get(WebSession, admin.id_hash)
            assert row is not None
            row.sudo_until = None
    return admin


def user_row(harness: WebHarness, address: str) -> User | None:
    with session_scope(harness.factory) as session:
        row = session.scalar(select(User).where(User.primary_address == address))
        if row is not None:
            session.expunge(row)
        return row


def deliver_mail(harness: WebHarness, address: str, subject: str = "hello", count: int = 1) -> None:
    from pyexchangeserver.delivery import deliver
    from pyexchangeserver.store import user_by_address

    with session_scope(harness.factory) as session:
        user = user_by_address(session, address)
        assert user is not None and user.mailbox is not None
        for number in range(count):
            raw = (
                f"From: someone@elsewhere.invalid\r\nTo: {address}\r\nSubject: {subject}\r\n"
                f"Message-ID: <m{number}@t.invalid>\r\n\r\nthe body of {subject}\r\n"
            ).encode()
            deliver(session, user.mailbox, raw, hooks=False)


async def finish_job(admin: Admin, response: Any, *, timeout: float = 30.0) -> str:
    """Follow a 303 to ``/admin/jobs/<id>`` and wait until the job has ended: the page's text."""
    import asyncio

    assert response.status == 303, await response.text()
    path = response.headers["Location"]
    assert path.startswith("/admin/jobs/"), path
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        text = await (await admin.browser.get(path)).text()
        if 'data-state="running"' not in text:
            return text
        assert loop.time() < deadline, "the job did not end"
        await asyncio.sleep(0.05)
