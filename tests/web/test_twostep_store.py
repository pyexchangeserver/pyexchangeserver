"""The two-step store functions -- replay, recovery codes and the per-user budget."""

from __future__ import annotations

import json
import logging
import threading
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import update

from pyexchangeserver import security
from pyexchangeserver.store import User, WebPending, WebSession, WebTotp, session_scope
from pyexchangeserver.web.core import totp
from pyexchangeserver.web.core.twostep import (
    FORGET_ONE_EVERY,
    LOCK_MAX,
    PENDING_ATTEMPTS,
    PENDING_LIFETIME,
    WRONG_CODE_LIMIT,
    CodeVerdict,
    PendingSignIn,
    StepStatus,
    TwoStepLocked,
    begin_sign_in,
    check_code,
    complete_sign_in,
    disable_two_step,
    enable_two_step,
    lock_duration,
    pending_exists,
    two_step_status,
)

from .harness import TotpSetup, WebFactory, WebHarness, WebUser, add_session, add_totp, table_rows

T0 = datetime(2026, 10, 18, 12, 0, 5, tzinfo=UTC)


async def _world(make_web: WebFactory) -> tuple[WebHarness, WebUser, TotpSetup]:
    harness = await make_web(signed_in=False)
    user = harness.add_user("alice@example.invalid")
    return harness, user, add_totp(harness.factory, user, now=T0 - timedelta(hours=1))


def _code(setup: TotpSetup, now: datetime, steps: int = 0) -> str:
    return totp.code_for_step(setup.secret, totp.step_at(now) + steps)


def _check(harness: WebHarness, user: WebUser, typed: str, now: datetime) -> CodeVerdict:
    with session_scope(harness.factory) as session:
        row = session.get(WebTotp, user.user_id)
        assert row is not None
        return check_code(session, row, typed, now, "alice")


def _row(harness: WebHarness) -> WebTotp:
    (row,) = table_rows(harness, WebTotp)
    return row  # type: ignore[no-any-return]


def _begin(harness: WebHarness, user: WebUser, now: datetime) -> PendingSignIn:
    with session_scope(harness.factory) as session:
        row = session.get(User, user.user_id)
        assert row is not None
        outcome = begin_sign_in(
            session,
            user_id=user.user_id,
            password_hash=row.password_hash,
            keep=False,
            next_path=None,
            user_agent="",
            ip=None,
            now=now,
        )
    assert isinstance(outcome, PendingSignIn)
    return outcome


# ---- setup ---------------------------------------------------------------------------------


async def test_setup_needs_a_right_code_and_stores_only_hashes_of_ten_recovery_codes(
    make_web: WebFactory,
) -> None:
    harness = await make_web(signed_in=False)
    user = harness.add_user("alice@example.invalid")
    secret = totp.new_secret()
    with session_scope(harness.factory) as session:
        assert enable_two_step(session, user.user_id, secret, "000000", T0) is None
        assert enable_two_step(session, user.user_id, "not a secret", "123456", T0) is None
    assert table_rows(harness, WebTotp) == []
    with session_scope(harness.factory) as session:
        codes = enable_two_step(
            session, user.user_id, secret, totp.code_for_step(secret, totp.step_at(T0)), T0
        )
    assert codes is not None and len(codes) == 10 and len(set(codes)) == 10
    row = _row(harness)
    assert row.secret == secret and row.last_used_step == totp.step_at(T0)
    stored = json.loads(row.recovery_hashes)
    assert stored == [totp.recovery_hash(c) for c in codes]
    assert not any(c.replace("-", "") in row.recovery_hashes for c in codes)  # no plain code kept
    with session_scope(harness.factory) as session:  # already on: nothing changes
        assert enable_two_step(session, user.user_id, totp.new_secret(), "123456", T0) is None
        assert two_step_status(session, user.user_id).recovery_codes_left == 10
    assert _row(harness).secret == secret


async def test_the_confirming_code_cannot_sign_in(make_web: WebFactory) -> None:
    harness = await make_web(signed_in=False)
    user = harness.add_user("alice@example.invalid")
    secret = totp.new_secret()
    code = totp.code_for_step(secret, totp.step_at(T0))
    with session_scope(harness.factory) as session:
        assert enable_two_step(session, user.user_id, secret, code, T0) is not None
    assert _check(harness, user, code, T0) is CodeVerdict.WRONG


# ---- one use ---------------------------------------------------------------------------------


async def test_a_code_is_accepted_once_and_older_steps_after_it_are_refused(
    make_web: WebFactory,
) -> None:
    harness, user, setup = await _world(make_web)
    now = T0 + timedelta(minutes=10)
    assert _check(harness, user, _code(setup, now), now) is CodeVerdict.ACCEPTED
    assert _check(harness, user, _code(setup, now), now) is CodeVerdict.WRONG  # replay
    assert _check(harness, user, _code(setup, now, -1), now) is CodeVerdict.WRONG  # older step
    assert _check(harness, user, _code(setup, now, 1), now) is CodeVerdict.ACCEPTED  # newer


async def test_two_concurrent_submissions_of_one_code_one_wins(make_web: WebFactory) -> None:
    harness, user, setup = await _world(make_web)
    now = T0 + timedelta(minutes=10)
    code = _code(setup, now)
    barrier = threading.Barrier(2)
    verdicts: list[CodeVerdict] = []

    def attempt() -> None:
        barrier.wait()
        verdicts.append(_check(harness, user, code, now))

    threads = [threading.Thread(target=attempt) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(v.value for v in verdicts) == ["accepted", "wrong"]


async def test_each_recovery_code_works_once(make_web: WebFactory) -> None:
    harness, user, setup = await _world(make_web)
    first, second = setup.recovery_codes[:2]
    assert _check(harness, user, first, T0) is CodeVerdict.ACCEPTED
    assert _check(harness, user, first, T0) is CodeVerdict.WRONG
    assert _check(harness, user, second.lower().replace("-", " "), T0) is CodeVerdict.ACCEPTED
    assert len(json.loads(_row(harness).recovery_hashes)) == 8


async def test_two_concurrent_submissions_of_one_recovery_code_one_wins(
    make_web: WebFactory,
) -> None:
    harness, user, setup = await _world(make_web)
    barrier = threading.Barrier(2)
    verdicts: list[CodeVerdict] = []

    def attempt() -> None:
        barrier.wait()
        verdicts.append(_check(harness, user, setup.recovery_codes[0], T0))

    threads = [threading.Thread(target=attempt) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(v.value for v in verdicts) == ["accepted", "wrong"]


# ---- the budget ----------------------------------------------------------------------------


def test_the_lock_is_15_minutes_doubling_up_to_24_hours() -> None:
    minutes = [lock_duration(level) // timedelta(minutes=1) for level in range(9)]
    assert minutes == [15, 30, 60, 120, 240, 480, 960, 1440, 1440]
    assert lock_duration(10_000) == LOCK_MAX


async def test_ten_wrong_codes_lock_the_user_even_for_a_right_code(
    make_web: WebFactory, caplog: pytest.LogCaptureFixture
) -> None:
    harness, user, setup = await _world(make_web)
    caplog.set_level(logging.WARNING)
    for _ in range(WRONG_CODE_LIMIT - 1):
        assert _check(harness, user, "000000", T0) is CodeVerdict.WRONG
    assert "locked" not in caplog.text
    assert _check(harness, user, "000000", T0) is CodeVerdict.LOCKED
    row = _row(harness)
    assert row.locked_until == T0 + timedelta(minutes=15) and row.lock_level == 1
    assert "web two-step locked for alice until" in caplog.text
    # a right code is refused while locked, and does not count as a new wrong code
    assert _check(harness, user, _code(setup, T0), T0) is CodeVerdict.LOCKED
    after = T0 + timedelta(minutes=14)
    assert _check(harness, user, _code(setup, after), after) is CodeVerdict.LOCKED
    over = T0 + timedelta(minutes=16)
    assert _check(harness, user, _code(setup, over), over) is CodeVerdict.ACCEPTED


async def test_each_further_lock_doubles_and_a_right_code_resets_the_level(
    make_web: WebFactory,
) -> None:
    harness, user, setup = await _world(make_web)
    now = T0
    expected = [15, 30, 60, 120]
    for minutes in expected:
        for _ in range(WRONG_CODE_LIMIT):
            verdict = _check(harness, user, "000000", now)
        assert verdict is CodeVerdict.LOCKED
        assert _row(harness).locked_until == now + timedelta(minutes=minutes)
        now += timedelta(minutes=minutes, seconds=1)
    assert _row(harness).lock_level == 4
    assert _check(harness, user, _code(setup, now), now) is CodeVerdict.ACCEPTED
    row = _row(harness)
    assert row.lock_level == 0 and row.fail_count == 0 and row.locked_until is None


async def test_ten_quick_wrong_codes_lock(make_web: WebFactory) -> None:
    harness, user, _setup = await _world(make_web)
    for _ in range(WRONG_CODE_LIMIT - 1):
        _check(harness, user, "000000", T0)
    # an hour later the earlier wrong codes still count: the next one is the tenth
    assert _check(harness, user, "000000", T0 + timedelta(hours=1)) is CodeVerdict.LOCKED
    assert _row(harness).lock_level == 1


async def test_the_count_forgets_one_wrong_code_every_eight_hours(make_web: WebFactory) -> None:
    """A day later three of nine wrong codes are forgotten, not all nine: the fourth new one locks.
    (A fixed day-long window that started again let nine guesses a day go on for ever.)"""
    assert timedelta(hours=8) == FORGET_ONE_EVERY
    harness, user, _setup = await _world(make_web)
    for _ in range(WRONG_CODE_LIMIT - 1):
        _check(harness, user, "000000", T0)
    later = T0 + timedelta(hours=24, seconds=1)
    for _ in range(3):
        assert _check(harness, user, "000000", later) is CodeVerdict.WRONG
    assert _check(harness, user, "000000", later) is CodeVerdict.LOCKED


async def test_a_few_typos_a_day_never_lock(make_web: WebFactory) -> None:
    harness, user, _setup = await _world(make_web)
    verdicts = [
        _check(harness, user, "000000", T0 + timedelta(days=day, hours=hour))
        for day in range(30)
        for hour in (9, 17, 22)
    ]
    assert CodeVerdict.LOCKED not in verdicts
    assert _row(harness).lock_level == 0


async def test_slow_code_guessing_below_the_hourly_limit_is_eventually_locked(
    make_web: WebFactory,
) -> None:
    """Audit A5: nine wrong codes an hour, every hour, used to go on for ever (a fixed one-hour
    window) without a lock, an escalation or a monitor alert: ~216 guesses a day for someone who
    knows the password. Over a day they now add up to a lock."""
    harness, user, _setup = await _world(make_web)
    verdicts = [
        _check(harness, user, "000000", T0 + timedelta(hours=hour, minutes=minute))
        for hour in range(24)
        for minute in range(9)
    ]
    assert CodeVerdict.LOCKED in verdicts, "216 wrong codes in a day never locked the code step"
    assert verdicts.index(CodeVerdict.LOCKED) == WRONG_CODE_LIMIT - 1  # the tenth wrong code
    assert _row(harness).lock_level >= 1


async def test_recovery_codes_count_against_the_same_budget(make_web: WebFactory) -> None:
    harness, user, _setup = await _world(make_web)
    for i in range(WRONG_CODE_LIMIT - 1):
        assert _check(harness, user, f"ABCD-EFGH-IJKL-{i:04d}", T0) is CodeVerdict.WRONG
    assert _check(harness, user, "000000", T0) is CodeVerdict.LOCKED


async def test_wrong_codes_do_not_touch_another_users_budget(make_web: WebFactory) -> None:
    harness, user, _setup = await _world(make_web)
    other = harness.add_user("bob@example.invalid")
    add_totp(harness.factory, other, now=T0)
    for _ in range(WRONG_CODE_LIMIT):
        _check(harness, user, "000000", T0)
    with session_scope(harness.factory) as session:
        row = session.get(WebTotp, other.user_id)
        assert row is not None and row.fail_count == 0 and row.locked_until is None


async def test_a_wrong_code_is_logged_without_the_code(
    make_web: WebFactory, caplog: pytest.LogCaptureFixture
) -> None:
    harness, user, setup = await _world(make_web)
    caplog.set_level(logging.WARNING)
    _check(harness, user, "135790", T0)
    assert "wrong code after a correct password for alice" in caplog.text
    assert "135790" not in caplog.text and setup.secret not in caplog.text


# ---- pending sign-ins ----------------------------------------------------------------------


async def test_a_password_step_for_a_user_with_two_step_makes_a_pending_row_not_a_session(
    make_web: WebFactory,
) -> None:
    harness, user, _setup = await _world(make_web)
    pending = _begin(harness, user, T0)
    (row,) = table_rows(harness, WebPending)
    assert row.user_id == user.user_id and row.attempts == 0
    assert row.expires_at == T0 + PENDING_LIFETIME == pending.expires_at
    assert table_rows(harness, WebSession) == []


async def test_a_locked_user_gets_no_pending_row(make_web: WebFactory) -> None:
    harness, user, _setup = await _world(make_web)
    for _ in range(WRONG_CODE_LIMIT):
        _check(harness, user, "000000", T0)
    with session_scope(harness.factory) as session:
        outcome = begin_sign_in(
            session,
            user_id=user.user_id,
            password_hash="x",
            keep=False,
            next_path=None,
            user_agent="",
            ip=None,
            now=T0,
        )
    assert isinstance(outcome, TwoStepLocked) and outcome.until == T0 + timedelta(minutes=15)
    assert table_rows(harness, WebPending) == []


def _complete(harness: WebHarness, id_hash: str, code: str, now: datetime):  # noqa: ANN202
    with session_scope(harness.factory) as session:
        return complete_sign_in(session, id_hash, code, user_agent="", ip=None, now=now)


async def test_five_wrong_codes_end_the_pending_sign_in_even_for_a_right_code_after(
    make_web: WebFactory,
) -> None:
    harness, user, setup = await _world(make_web)
    from pyexchangeserver.web.core.sessions import id_hash_of_cookie

    pending = _begin(harness, user, T0)
    id_hash = id_hash_of_cookie(pending.cookie_value)
    assert id_hash is not None
    for _ in range(PENDING_ATTEMPTS - 1):
        assert _complete(harness, id_hash, "000000", T0).status is StepStatus.WRONG
    assert _complete(harness, id_hash, "000000", T0).status is StepStatus.ENDED
    assert table_rows(harness, WebPending) == []
    assert _complete(harness, id_hash, _code(setup, T0), T0).status is StepStatus.GONE
    assert table_rows(harness, WebSession) == []


async def test_a_pending_sign_in_is_used_once_and_expires(make_web: WebFactory) -> None:
    harness, user, setup = await _world(make_web)
    from pyexchangeserver.web.core.sessions import id_hash_of_cookie

    first = id_hash_of_cookie(_begin(harness, user, T0).cookie_value)
    assert first is not None
    done = _complete(harness, first, _code(setup, T0), T0)
    assert done.status is StepStatus.SIGNED_IN and done.new_session is not None
    assert len(table_rows(harness, WebSession)) == 1 and table_rows(harness, WebPending) == []
    assert _complete(harness, first, _code(setup, T0, 1), T0).status is StepStatus.GONE

    later = T0 + timedelta(minutes=1)
    second = id_hash_of_cookie(_begin(harness, user, later).cookie_value)
    assert second is not None
    expired = later + PENDING_LIFETIME
    assert _complete(harness, second, _code(setup, expired, 1), expired).status is StepStatus.GONE
    assert len(table_rows(harness, WebSession)) == 1
    assert table_rows(harness, WebPending) == []


async def test_a_pending_sign_in_is_void_once_the_password_changed(make_web: WebFactory) -> None:
    """Audit A4: ``web_pending.pw_fp`` is the password step's fingerprint; the code step refuses a
    sign-in whose password changed since, spends no code and makes no session."""
    from pyexchangeserver.web.core.sessions import id_hash_of_cookie

    harness, user, setup = await _world(make_web)
    id_hash = id_hash_of_cookie(_begin(harness, user, T0).cookie_value)
    assert id_hash is not None
    (row,) = table_rows(harness, WebPending)
    assert row.pw_fp and len(row.pw_fp) == 32
    with session_scope(harness.factory) as session:
        assert pending_exists(session, id_hash, T0)
        session.execute(
            update(User)
            .where(User.id == user.user_id)
            .values(password_hash=security.hash_password("a brand new password"))
        )
    with session_scope(harness.factory) as session:
        assert not pending_exists(session, id_hash, T0)
    done = _complete(harness, id_hash, _code(setup, T0), T0)
    assert done.status is StepStatus.GONE and done.new_session is None
    assert table_rows(harness, WebPending) == [] and table_rows(harness, WebSession) == []
    assert _row(harness).last_used_step < totp.step_at(T0)  # the code was not spent


async def test_a_pending_row_made_before_the_column_existed_is_refused(
    make_web: WebFactory,
) -> None:
    from pyexchangeserver.web.core.sessions import id_hash_of_cookie

    harness, user, setup = await _world(make_web)
    id_hash = id_hash_of_cookie(_begin(harness, user, T0).cookie_value)
    assert id_hash is not None
    with session_scope(harness.factory) as session:
        session.execute(update(WebPending).values(pw_fp=None))
    assert _complete(harness, id_hash, _code(setup, T0), T0).status is StepStatus.GONE
    assert table_rows(harness, WebSession) == []


async def test_a_session_from_the_code_step_carries_the_password_it_was_made_with(
    make_web: WebFactory,
) -> None:
    from pyexchangeserver.web.core.sessions import id_hash_of_cookie, password_fingerprint

    harness, user, setup = await _world(make_web)
    id_hash = id_hash_of_cookie(_begin(harness, user, T0).cookie_value)
    assert id_hash is not None
    (pending,) = table_rows(harness, WebPending)
    assert _complete(harness, id_hash, _code(setup, T0), T0).status is StepStatus.SIGNED_IN
    (stored,) = table_rows(harness, WebSession)
    assert stored.pw_fp == pending.pw_fp
    with session_scope(harness.factory) as session:
        row = session.get(User, user.user_id)
        assert row is not None and stored.pw_fp == password_fingerprint(row.password_hash)


async def test_enrolling_ends_every_other_session_and_pending_sign_in_of_the_user(
    make_web: WebFactory,
) -> None:
    """Audit A2: the store function itself, so no caller can forget it."""
    harness = await make_web(signed_in=False)
    user = harness.add_user("alice@example.invalid")
    bystander = harness.add_user("bob@example.invalid")
    add_totp(harness.factory, bystander, now=T0 - timedelta(hours=1))
    mine = add_session(harness.factory, user)
    older = add_session(harness.factory, user, keep=True)
    theirs = add_session(harness.factory, bystander)
    with session_scope(harness.factory) as session:
        _plant_pending(session, bystander.user_id, "bystander-pending")
        _plant_pending(session, user.user_id, "my-pending")
    secret = totp.new_secret()
    with session_scope(harness.factory) as session:
        codes = enable_two_step(
            session,
            user.user_id,
            secret,
            totp.code_for_step(secret, totp.step_at(T0)),
            T0,
            keep_session=mine.id_hash,
        )
    assert codes is not None
    remaining = {r.id_hash for r in table_rows(harness, WebSession)}
    assert remaining == {mine.id_hash, theirs.id_hash} and older.id_hash not in remaining
    assert [r.id_hash for r in table_rows(harness, WebPending)] == ["bystander-pending"]


async def test_enrolling_without_a_session_to_keep_ends_them_all(make_web: WebFactory) -> None:
    harness = await make_web(signed_in=False)
    user = harness.add_user("alice@example.invalid")
    add_session(harness.factory, user)
    add_session(harness.factory, user)
    secret = totp.new_secret()
    with session_scope(harness.factory) as session:
        assert enable_two_step(
            session, user.user_id, secret, totp.code_for_step(secret, totp.step_at(T0)), T0
        )
    assert table_rows(harness, WebSession) == []


async def test_a_refused_enrolment_ends_nothing(make_web: WebFactory) -> None:
    harness = await make_web(signed_in=False)
    user = harness.add_user("alice@example.invalid")
    add_session(harness.factory, user)
    with session_scope(harness.factory) as session:
        assert enable_two_step(session, user.user_id, totp.new_secret(), "000000", T0) is None
    assert len(table_rows(harness, WebSession)) == 1


def _plant_pending(session, user_id: int, id_hash: str) -> None:  # noqa: ANN001
    session.add(
        WebPending(
            id_hash=id_hash,
            user_id=user_id,
            created_at=T0,
            expires_at=T0 + PENDING_LIFETIME,
            keep=False,
            attempts=0,
        )
    )


async def test_turning_off_needs_a_right_code_and_counts_wrong_ones(make_web: WebFactory) -> None:
    harness, user, setup = await _world(make_web)

    def disable(code: str, now: datetime) -> CodeVerdict:
        with session_scope(harness.factory) as session:
            return disable_two_step(session, user.user_id, code, "alice", now)

    assert disable("000000", T0) is CodeVerdict.WRONG
    assert _row(harness).fail_count == 1
    assert disable(setup.recovery_codes[0], T0) is CodeVerdict.ACCEPTED
    assert table_rows(harness, WebTotp) == []
    assert disable("000000", T0) is CodeVerdict.ACCEPTED  # nothing to turn off
