"""Nine wrong second-factor codes a day go on for ever without a lock.

Attacker: someone who already holds ALICE's password (a phished or reused one) but not her second
factor, guessing the six-digit code on the web sign-in's code step.

Attack: the per-user budget (``twostep.check_code``) locks the code step after ten wrong codes
inside a FIXED 24-hour window that restarts at the first wrong code after it ends, and
``begin_sign_in``'s password step costs the attacker nothing (it does not touch the limiter, and a
pending sign-in ends after five wrong codes, so a second pending sign-in takes the remaining
four). Paced at nine a day the count never reaches ten: no lock, no escalation, ~3300 guesses a
year, for as long as the attacker cares to continue. (Each guess is a ~3 in a million chance; the
web monitor alerts from the fifth wrong code in a window, so this is visible, not prevented.)

Secure behaviour asserted: sixty days at nine wrong codes a day (540 guesses) must run into a lock
at some point -- the budget has a longer memory than one day (a sliding window or a lifetime
budget).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from pyexchangeserver.store import User, create_user, session_scope
from pyexchangeserver.web.core import totp
from pyexchangeserver.web.core.sessions import id_hash_of_cookie
from pyexchangeserver.web.core.twostep import (
    PENDING_ATTEMPTS,
    WRONG_CODE_LIMIT,
    PendingSignIn,
    StepStatus,
    TwoStepLocked,
    begin_sign_in,
    complete_sign_in,
    enable_two_step,
)

T0 = datetime(2026, 10, 18, 12, 0, 5, tzinfo=UTC)
DAYS = 60
PER_DAY = WRONG_CODE_LIMIT - 1  # nine: one short of the lock, every day
DAY = timedelta(hours=24, minutes=1)  # just past the fixed window, so each day starts a fresh count


def _wrong_code(secret: str, now: datetime, nth: int) -> str:
    """A six-digit code that is not valid at ``now`` (the attacker's miss)."""
    valid = {totp.code_for_step(secret, totp.step_at(now) + d) for d in (-1, 0, 1)}
    for candidate in range(nth, nth + 10):
        code = f"{candidate % 1_000_000:06d}"
        if code not in valid:
            return code
    raise AssertionError("no wrong code found")


def test_slow_wrong_code_guessing_is_eventually_locked(factory) -> None:  # noqa: ANN001
    with session_scope(factory) as db:
        user = create_user(db, "alice@example.com", "alices-password")
        user_id, password_hash = user.id, user.password_hash
        secret = totp.new_secret()
        assert (
            enable_two_step(db, user_id, secret, totp.code_for_step(secret, totp.step_at(T0)), T0)
            is not None
        )

    guesses = 0
    locked_on_day: int | None = None
    for day in range(DAYS):
        now = T0 + timedelta(hours=1) + day * DAY
        todays = 0
        while todays < PER_DAY and locked_on_day is None:
            # The attacker has the password: its step succeeds, and it yields a pending sign-in.
            with session_scope(factory) as db:
                outcome = begin_sign_in(
                    db,
                    user_id=user_id,
                    password_hash=password_hash,
                    keep=False,
                    next_path=None,
                    user_agent="",
                    ip="203.0.113.5",
                    now=now,
                )
            if isinstance(outcome, TwoStepLocked):
                locked_on_day = day
                break
            assert isinstance(outcome, PendingSignIn)
            id_hash = id_hash_of_cookie(outcome.cookie_value)
            assert id_hash is not None
            for _ in range(PENDING_ATTEMPTS):
                if todays == PER_DAY:
                    break
                now += timedelta(seconds=1)
                with session_scope(factory) as db:
                    result = complete_sign_in(
                        db,
                        id_hash,
                        _wrong_code(secret, now, guesses),
                        user_agent="",
                        ip="203.0.113.5",
                        now=now,
                    )
                guesses += 1
                todays += 1
                assert result.status is not StepStatus.SIGNED_IN
                if result.status is StepStatus.LOCKED:
                    locked_on_day = day
                    break
                if result.status is StepStatus.ENDED:
                    # five wrong codes end this pending sign-in; the next password step
                    # starts another
                    break
        if locked_on_day is not None:
            break

    with session_scope(factory) as db:
        assert db.get(User, user_id) is not None  # (the attacker never signed in)
    assert locked_on_day is not None, (
        f"{guesses} wrong second-factor codes over {DAYS} days at {PER_DAY} a day (a fresh 24 h "
        f"window each day) and the code step was never locked -- the budget forgets every 24 hours"
    )
