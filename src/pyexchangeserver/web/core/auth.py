"""Sign-in and sign-out.

``GET /signin`` is a plain form with a CSRF token from the pre-session cookie; ``POST /signin``
checks the credentials and starts a session:

* the username is the primary address **or an alias** (``store.user_by_address``; web only);
* the password is checked with ``security.verify_password`` directly, never through ``eas.auth``
  (the web may not import it, ``tests/web/test_import_rules.py``; nor does it cache a password);
* an unknown, inactive or password-less user is checked against a fixed dummy hash (the one in
  ``security``, which EAS, EWS, Autodiscover and SMTP use too), so the time taken does not say
  whether the account exists, and the page never says either;
* at most two argon2 checks run at once, on the web's own executor;
* the check runs inside ``HttpAuthGuard.attempt_credentials``: a blocked client address is refused
  before any argon2 work, a repeat of a credential that already failed counts for nothing, and a
  failure counts in the one limiter EAS, EWS and SMTP share. Wrong passwords on the web block the
  address everywhere, and the other way round;
* the checks of one limiter key (an address, an IPv6 /64) run one at a time
  (:class:`~pyexchangeserver.web.core.turns.Turns`), so each sees the block the one before it
  caused; a full queue is answered like a block, without argon2;
* a new session id is made every time (no fixation); ``next`` is honoured only when it is a local
  GET route (:func:`~pyexchangeserver.web.core.sessions.next_path`), is read from the signed
  pre-session cookie rather than a form field, and every redirect is a relative path.

Two-step sign-in (:mod:`.twostep`): the password step always runs with
``record_success=False``. A user without a ``web_totp`` row gets a session at once and the success
is recorded then; a user with one gets a ``web_pending`` row and the single-use pending cookie
instead, the code page (``/signin/code``) asks for a code or a recovery code, and the success is
recorded only when that code is accepted. Wrong codes never reach the shared IP limiter: they are
a per-user budget in the ``web_totp`` row. With ``PYEXCHANGE_WEB_REQUIRE_TOTP`` a user without
two-step still gets a session, but the session gate lets them open nothing except the setup page.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime

from aiohttp import web
from argon2.exceptions import InvalidHashError, VerificationError
from sqlalchemy.orm import Session

from ... import security
from ...accesslog import AccessRecord, access_record
from ...httpguard import HttpAuthGuard, SignInBlockedError, SignInRefusedError
from ...security import dummy_hash
from ...store import user_by_address
from .components.signin import code_content, locked_content, signin_content
from .dbwork import DbWork
from .render import Page, redirect, render_page
from .sessions import (
    SESSION_KEY,
    SIGN_IN_CODE_PATH,
    SIGN_IN_PATH,
    NewSession,
    PreSession,
    SessionInfo,
    SessionManager,
    delete_pending,
    delete_session,
    id_hash_of_cookie,
    next_path,
)
from .turns import QueueFullError, Turns
from .twostep import (
    PENDING_LIFETIME,
    PendingSignIn,
    StepStatus,
    TwoStepLocked,
    begin_sign_in,
    complete_sign_in,
    pending_exists,
)

logger = logging.getLogger(__name__)

#: Argon2 verifications running at once.
MAX_CONCURRENT_VERIFICATIONS = 2
#: Longest address and password the form accepts (longer is simply wrong).
MAX_USERNAME = 320
MAX_PASSWORD = 1024
#: The stylesheet of the two-step pages (and of the setup page in Settings).
TWO_STEP_STYLES = ("css/two-step.css",)
ENDED_NOTICE = "Too many wrong codes. Sign in again."
TIMED_OUT_NOTICE = "That sign-in is no longer valid (it timed out or was used). Sign in again."
#: The dbwork key sign-ins share (their per-key in-flight limit).
_SIGN_IN_KEY = "signin"


@dataclass(frozen=True, slots=True)
class LoginCandidate:
    user_id: int
    address: str
    password_hash: str
    is_active: bool


def find_login(session: Session, typed: str) -> LoginCandidate | None:
    """The user a typed address or alias stands for, as plain values."""
    if not typed:
        return None
    user = user_by_address(session, typed)
    if user is None:
        return None
    return LoginCandidate(user.id, user.primary_address, user.password_hash, user.is_active)


def _verify(password_hash: str, password: str) -> bool:
    try:
        return security.verify_password(password_hash, password)
    except (InvalidHashError, VerificationError):
        return False


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


class SignInBusyError(SignInRefusedError):
    """Too many credential checks are waiting (for this address or in all): none was made, and the
    attempt counts for nothing in the limiter."""


class SignIn:
    """The sign-in / sign-out handlers of one web app."""

    def __init__(
        self,
        sessions: SessionManager,
        dbwork: DbWork,
        guard: HttpAuthGuard,
        *,
        turns: Turns | None = None,
    ) -> None:
        self.sessions = sessions
        self.dbwork = dbwork
        self.guard = guard
        self._verifications = asyncio.Semaphore(MAX_CONCURRENT_VERIFICATIONS)
        self._turns = turns or Turns()
        dummy_hash()  # pay for it at start-up, not on the first unknown user

    # -- the guarded check -----------------------------------------------------------------

    @asynccontextmanager
    async def guarded_check(
        self,
        request: web.Request,
        record: AccessRecord,
        username: str,
        password: str,
        *,
        record_success: bool = False,
    ) -> AsyncIterator[None]:
        """Where every web credential check runs (sign-in, turning two-step off): the body inside
        ``HttpAuthGuard.attempt_credentials``, but only when it is this client address's turn.

        The checks of one limiter key wait for each other, so the block the previous failure
        caused is seen before the next guess is verified; a full queue raises
        :class:`SignInBusyError` before the limiter or argon2 is touched.
        """
        try:
            async with self._turns.turn(self.guard.limiter_key(request)):
                with self.guard.attempt_credentials(
                    request, record, username, password, record_success=record_success
                ):
                    yield
        except QueueFullError:
            raise SignInBusyError("too many sign-in checks waiting") from None

    # -- the credential check --------------------------------------------------------------

    async def check_credentials(self, typed: str, password: str) -> LoginCandidate:
        """The user whose password this is; raises :class:`SignInRefusedError` when it is nobody's.

        One argon2 verification happens whatever the outcome (against the dummy hash when there
        is no usable account), so a missing account is no faster than a wrong password.
        """
        candidate = await self.dbwork.read(find_login, typed, key=_SIGN_IN_KEY)
        usable = (
            candidate is not None
            and candidate.is_active
            and bool(candidate.password_hash)
            and len(password) <= MAX_PASSWORD
        )
        stored = candidate.password_hash if usable and candidate is not None else dummy_hash()
        async with self._verifications:
            matches = await self.dbwork.compute(_verify, stored, password, key=_SIGN_IN_KEY)
        if not (usable and matches) or candidate is None:
            raise SignInRefusedError("wrong username or password")
        return candidate

    # -- handlers --------------------------------------------------------------------------

    def _signin_page(
        self,
        request: web.Request,
        pre: PreSession,
        *,
        status: int = 200,
        username: str = "",
        failed: bool = False,
        keep: bool = False,
        notice: str | None = None,
    ) -> web.Response:
        page = Page(
            title="Sign in - Webmail",
            content=signin_content(
                csrf_token=self.sessions.codec.token(pre.nonce),
                username=username,
                failed=failed,
                keep=keep,
                notice=notice,
            ),
            chrome=False,
        )
        return render_page(request, page, status=status)

    def _code_page(
        self, request: web.Request, pre: PreSession, *, failed: bool = False
    ) -> web.Response:
        page = Page(
            title="Two-step sign-in - Webmail",
            content=code_content(csrf_token=self.sessions.codec.token(pre.nonce), failed=failed),
            chrome=False,
            styles=TWO_STEP_STYLES,
        )
        return render_page(request, page, status=401 if failed else 200)

    def _locked_page(self, request: web.Request, until: datetime) -> web.Response:
        page = Page(
            title="Two-step sign-in locked - Webmail",
            content=locked_content(until),
            chrome=False,
            styles=TWO_STEP_STYLES,
        )
        return render_page(request, page, status=429)

    async def get_signin(self, request: web.Request) -> web.Response:
        """The form. A signed-in browser goes on to where it wanted to be."""
        wanted = next_path(request.app, request.query.get("next"))
        if isinstance(request.get(SESSION_KEY), SessionInfo):
            return redirect(request, wanted or "/")
        existing = self.sessions.pre_session(request)
        pre = PreSession(existing.nonce if existing else self.sessions.codec.new_nonce(), wanted)
        response = self._signin_page(request, pre)
        if existing is None or existing.next != wanted:
            self.sessions.set_pre_cookie(response, pre)
        return response

    async def post_signin(self, request: web.Request) -> web.Response:
        pre = self.sessions.pre_session(request)
        if pre is None:  # the CSRF check already needed it; belt and braces
            raise web.HTTPForbidden
        form = await request.post()
        typed = _text(form.get("username")).strip()[:MAX_USERNAME]
        password = _text(form.get("password"))
        keep = _text(form.get("keep")) == "1"
        record = access_record(request)

        def failed() -> web.Response:
            return self._signin_page(
                request, pre, status=401, username=typed, failed=True, keep=keep
            )

        try:
            async with self.guarded_check(request, record, typed, password):
                candidate = await self.check_credentials(typed, password)
        except SignInBlockedError:
            logger.warning("web sign-in refused: the client address is blocked by the limiter")
            return failed()
        except SignInBusyError:
            logger.warning("web sign-in refused: too many sign-ins from this address at once")
            return failed()
        except SignInRefusedError:
            return failed()

        outcome = await self.dbwork.write(
            begin_sign_in,
            user_id=candidate.user_id,
            password_hash=candidate.password_hash,
            keep=keep,
            next_path=next_path(request.app, pre.next),
            user_agent=request.headers.get("User-Agent", ""),
            ip=record.ip or request.remote,
            key=_SIGN_IN_KEY,
        )
        if outcome is None:  # the account was disabled between the password check and now
            return failed()
        record.user = candidate.address
        if isinstance(outcome, TwoStepLocked):
            return self._locked_page(request, outcome.until)
        if isinstance(outcome, PendingSignIn):
            previous = self.sessions.pending_id_hash(request)
            if previous is not None:  # a second password step replaces this browser's first
                await self.dbwork.write(delete_pending, previous, key=_SIGN_IN_KEY)
            response = redirect(request, SIGN_IN_CODE_PATH)
            self.sessions.set_pending_cookie(
                response, outcome.cookie_value, int(PENDING_LIFETIME.total_seconds())
            )
            return response
        self.guard.record_credentials_success(request, record, typed)
        return await self._signed_in(request, pre.next, outcome)

    async def _signed_in(
        self, request: web.Request, wanted: str | None, new: NewSession
    ) -> web.Response:
        """The redirect that finishes a sign-in: the session cookie, the other cookies gone, and
        this browser's older session (if it had one) ended."""
        previous = request.cookies.get(self.sessions.names.session)
        previous_hash = id_hash_of_cookie(previous) if previous else None
        if previous_hash is not None:  # signing in again replaces this browser's old session
            await self.dbwork.write(delete_session, previous_hash, key=_SIGN_IN_KEY)
        response = redirect(request, next_path(request.app, wanted) or "/")
        self.sessions.set_session_cookie(response, new)
        self.sessions.clear_cookie(response, self.sessions.names.pre)
        self.sessions.clear_cookie(response, self.sessions.names.pending)
        return response

    async def get_code(self, request: web.Request) -> web.Response:
        """The second step's form (a code or a recovery code), while a pending sign-in exists."""
        if isinstance(request.get(SESSION_KEY), SessionInfo):
            return redirect(request, "/")
        pre = self.sessions.pre_session(request)
        pending = self.sessions.pending_id_hash(request)
        if pre is None or pending is None:
            return redirect(request, SIGN_IN_PATH)
        if not await self.dbwork.read(pending_exists, pending, key=_SIGN_IN_KEY):
            return redirect(request, SIGN_IN_PATH)
        return self._code_page(request, pre)

    async def post_code(self, request: web.Request) -> web.Response:
        pre = self.sessions.pre_session(request)
        if pre is None:  # the CSRF check already needed it; belt and braces
            raise web.HTTPForbidden
        pending = self.sessions.pending_id_hash(request)
        if pending is None:
            return redirect(request, SIGN_IN_PATH)
        form = await request.post()
        record = access_record(request)
        result = await self.dbwork.write(
            complete_sign_in,
            pending,
            _text(form.get("code")),
            user_agent=request.headers.get("User-Agent", ""),
            ip=record.ip or request.remote,
            key=_SIGN_IN_KEY,
        )
        if result.status is StepStatus.WRONG:
            return self._code_page(request, pre, failed=True)
        if result.status is StepStatus.SIGNED_IN and result.new_session is not None:
            record.user = result.address
            self.guard.record_credentials_success(request, record, result.address)
            return await self._signed_in(request, result.next_path, result.new_session)
        if result.status is StepStatus.LOCKED and result.locked_until is not None:
            response = self._locked_page(request, result.locked_until)
        elif result.status is StepStatus.ENDED:
            response = self._signin_page(request, pre, status=401, notice=ENDED_NOTICE)
        else:
            response = self._signin_page(request, pre, status=401, notice=TIMED_OUT_NOTICE)
        self.sessions.clear_cookie(response, self.sessions.names.pending)
        return response

    async def post_signout(self, request: web.Request) -> web.Response:
        info = request.get(SESSION_KEY)
        if isinstance(info, SessionInfo):
            await self.dbwork.write(delete_session, info.id_hash, key=info.id_hash)
        response = redirect(request, SIGN_IN_PATH)
        self.sessions.clear_cookie(response, self.sessions.names.session)
        return response

    def routes(self) -> list[web.RouteDef]:
        return [
            web.get(SIGN_IN_PATH, self.get_signin),
            web.post(SIGN_IN_PATH, self.post_signin),
            web.get(SIGN_IN_CODE_PATH, self.get_code),
            web.post(SIGN_IN_CODE_PATH, self.post_code),
            web.post("/signout", self.post_signout),
        ]
