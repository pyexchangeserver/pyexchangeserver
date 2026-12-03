"""``/settings/two-step``: set up two-step sign-in, show the recovery codes once, turn it off."""

from __future__ import annotations

import logging
from urllib.parse import urlsplit

from aiohttp import web
from htpy import Node
from sqlalchemy.orm import Session

from ....accesslog import access_record
from ....adminops import enrol
from ....httpguard import SignInBlockedError, SignInRefusedError
from ....store import User
from ...core import totp
from ...core.auth import TWO_STEP_STYLES, SignIn, SignInBusyError
from ...core.dbwork import DbWork
from ...core.render import Page, redirect, render_page
from ...core.sessions import TWO_STEP_SETUP_PATH, session_of
from ...core.twostep import CodeVerdict, disable_two_step, enable_two_step, two_step_status
from .two_step_views import (
    DISABLE_FAILED_MESSAGE,
    disable_locked_message,
    enabled_content,
    recovery_codes_content,
    setup_content,
)

logger = logging.getLogger(__name__)

TITLE = "Two-step sign-in - Webmail"


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _needs_enrol_code(session: Session, user_id: int) -> bool:
    user = session.get(User, user_id)
    return user is not None and enrol.required(session, user)


def enable_with_code(
    session: Session,
    user_id: int,
    secret: str,
    code: str,
    enrol_code: str,
    *,
    keep_session: str,
    ip: str,
) -> tuple[list[str] | None, bool]:
    """Turn two-step on. An admin account needs the one-time enrolment code as well; the
    code is spent only when the two-step really went on. Returns ``(recovery codes, the enrolment
    code was refused)``; one transaction."""
    user = session.get(User, user_id)
    if user is None:
        return None, False
    needed = enrol.required(session, user)
    if needed and enrol.check(session, user, enrol_code, ip=ip) is not enrol.Verdict.OK:
        return None, True
    codes = enable_two_step(session, user_id, secret, code, keep_session=keep_session)
    if codes is not None and needed:
        enrol.spend(session, user)
        enrol.enrolled(session, user, ip=ip)
    return codes, False


class TwoStepSettings:
    def __init__(self, dbwork: DbWork, signin: SignIn, *, require: bool, origin: str) -> None:
        self.dbwork = dbwork
        self.signin = signin
        self.require = require
        # What the authenticator app lists the account under: the site's host name.
        self.issuer = urlsplit(origin).hostname or "Webmail"

    def _page(self, request: web.Request, content: Node, status: int = 200) -> web.Response:
        page = Page(title=TITLE, content=content, styles=TWO_STEP_STYLES)
        return render_page(request, page, status=status)

    async def _setup_page(
        self,
        request: web.Request,
        secret: str,
        *,
        failed: bool = False,
        enrol_failed: bool = False,
    ) -> web.Response:
        info = session_of(request)
        enrol_required = await self.dbwork.read(_needs_enrol_code, info.user_id, key=info.id_hash)
        content = setup_content(
            csrf_token=info.csrf_token,
            secret=secret,
            account=info.address,
            issuer=self.issuer,
            failed=failed,
            required=self.require,
            enrol_required=enrol_required,
            enrol_failed=enrol_failed,
        )
        return self._page(request, content, status=422 if failed or enrol_failed else 200)

    async def get_page(self, request: web.Request) -> web.Response:
        info = session_of(request)
        status = await self.dbwork.read(two_step_status, info.user_id, key=info.id_hash)
        if status.enabled:
            return self._page(
                request,
                enabled_content(csrf_token=info.csrf_token, status=status, required=self.require),
            )
        return await self._setup_page(request, totp.new_secret())

    async def post_enable(self, request: web.Request) -> web.Response:
        info = session_of(request)
        form = await request.post()
        secret = _text(form.get("secret"))
        record = access_record(request)
        codes, enrol_refused = await self.dbwork.write(
            enable_with_code,
            info.user_id,
            secret,
            _text(form.get("code")),
            _text(form.get("enrol_code")),
            keep_session=info.id_hash,
            ip=record.ip or request.remote or "",
            key=info.id_hash,
        )
        if enrol_refused:
            return await self._setup_page(request, secret, enrol_failed=True)
        if codes is not None:
            return self._page(request, recovery_codes_content(codes))
        status = await self.dbwork.read(two_step_status, info.user_id, key=info.id_hash)
        if status.enabled or not totp.is_valid_secret(secret):
            return redirect(request, TWO_STEP_SETUP_PATH)
        return await self._setup_page(request, secret, failed=True)

    async def post_disable(self, request: web.Request) -> web.Response:
        info = session_of(request)
        if self.require:
            raise web.HTTPForbidden
        form = await request.post()
        password = _text(form.get("password"))
        record = access_record(request)

        async def failed(message: str) -> web.Response:
            status = await self.dbwork.read(two_step_status, info.user_id, key=info.id_hash)
            content = enabled_content(
                csrf_token=info.csrf_token, status=status, required=False, error=message
            )
            return self._page(request, content, status=422)

        try:
            async with self.signin.guarded_check(request, record, info.address, password):
                await self.signin.check_credentials(info.address, password)
        except SignInBlockedError:
            logger.warning("web two-step turn-off refused: the client address is blocked")
            return await failed(DISABLE_FAILED_MESSAGE)
        except SignInBusyError:
            logger.warning("web two-step turn-off refused: too many sign-ins from this address")
            return await failed(DISABLE_FAILED_MESSAGE)
        except SignInRefusedError:
            return await failed(DISABLE_FAILED_MESSAGE)
        who = f"{info.address} from {record.ip or request.remote or 'an unknown address'}"
        verdict = await self.dbwork.write(
            disable_two_step, info.user_id, _text(form.get("code")), who, key=info.id_hash
        )
        if verdict is CodeVerdict.ACCEPTED:
            return redirect(request, TWO_STEP_SETUP_PATH)
        if verdict is CodeVerdict.LOCKED:
            return await failed(disable_locked_message())
        return await failed(DISABLE_FAILED_MESSAGE)

    def routes(self) -> list[web.RouteDef]:
        return [
            web.get(TWO_STEP_SETUP_PATH, self.get_page),
            web.post(f"{TWO_STEP_SETUP_PATH}/enable", self.post_enable),
            web.post(f"{TWO_STEP_SETUP_PATH}/disable", self.post_disable),
        ]
