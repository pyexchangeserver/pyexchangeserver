"""The two web UI checks of the monitor (``checks.check_webmail_signin`` and
``checks.check_web_totp_lock``): fake HTTPS servers via trustme, a real SQLite file with the real
schema, no network beyond loopback."""

from __future__ import annotations

import http.server
import re
import socket
import sqlite3
import ssl
import threading
import types
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import trustme

from pyxops import checks, monitor
from pyxops.alerts import Result
from pyxops.checks import Deps, Thresholds
from pyxops.common import Settings, load_secrets

NOW = datetime(2026, 10, 20, 9, 0, tzinfo=UTC)
HOST = "webmail.test"


def deps_for(box: Settings, **kw: object) -> Deps:
    d = Deps(settings=box, now=lambda: NOW.timestamp())
    for k, v in kw.items():
        setattr(d, k, v)
    return d


# --------------------------------------------------------------------------- #
# the sign-in page
# --------------------------------------------------------------------------- #


@pytest.fixture(scope="module")
def ca(tmp_path_factory: pytest.TempPathFactory) -> tuple[trustme.CA, Path]:
    authority = trustme.CA()
    path = tmp_path_factory.mktemp("webmail-ca") / "ca.pem"
    authority.cert_pem.write_to_path(str(path))
    return authority, path


@contextmanager
def signin_server(
    authority: trustme.CA,
    status: int = 200,
    family: int = socket.AF_INET,
    hang: bool = False,
) -> Iterator[int]:
    """A TLS server for ``webmail.test`` answering ``GET /signin`` with ``status`` (anything else
    404), or never answering when ``hang``."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    authority.issue_cert(HOST).configure_cert(ctx)
    release = threading.Event()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if hang:
                release.wait(5)
                return
            self.send_response(status if self.path == "/signin" else 404)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            pass

    class Srv(http.server.ThreadingHTTPServer):
        address_family = family
        daemon_threads = True

    srv = Srv(("::1" if family == socket.AF_INET6 else "127.0.0.1", 0), Handler)
    srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield srv.server_address[1]
    finally:
        release.set()
        srv.shutdown()
        srv.server_close()


def web_box(box: Settings, ca_file: Path, **kw: object) -> Settings:
    return replace(box, webmail_host=HOST, tls_ca_file=str(ca_file), **kw)


def resolve_v4(host: str, family: int) -> str | None:
    return "127.0.0.1" if family == socket.AF_INET else None


def test_signin_page_200_is_ok(box: Settings, ca) -> None:  # noqa: ANN001
    authority, ca_file = ca
    with signin_server(authority) as port:
        d = deps_for(web_box(box, ca_file, https_port=port), resolve=resolve_v4)
        res = checks.check_webmail_signin(d, "v4")
    assert res.ok and res.key == "http.webmail.v4" and "200" in res.detail, res


@pytest.mark.skipif(not socket.has_ipv6, reason="no IPv6 on this host")
def test_signin_page_200_over_ipv6_is_ok(box: Settings, ca) -> None:  # noqa: ANN001
    authority, ca_file = ca
    try:
        with signin_server(authority, family=socket.AF_INET6) as port:
            d = deps_for(
                web_box(box, ca_file, https_port=port),
                resolve=lambda h, f: "::1" if f == socket.AF_INET6 else None,
            )
            res = checks.check_webmail_signin(d, "v6")
    except OSError:
        pytest.skip("cannot bind ::1")
    assert res.ok and res.key == "http.webmail.v6", res


@pytest.mark.parametrize("status", [502, 503, 404])
def test_signin_page_bad_status_fails_with_the_status(
    box: Settings,
    ca,  # noqa: ANN001
    status: int,
) -> None:
    authority, ca_file = ca
    with signin_server(authority, status=status) as port:
        d = deps_for(web_box(box, ca_file, https_port=port), resolve=resolve_v4)
        res = checks.check_webmail_signin(d, "v4")
    assert not res.ok and str(status) in res.detail and "expected 200" in res.detail


def test_signin_page_timeout_fails(box: Settings, ca) -> None:  # noqa: ANN001
    authority, ca_file = ca
    with signin_server(authority, hang=True) as port:
        d = deps_for(
            web_box(box, ca_file, https_port=port),
            resolve=resolve_v4,
            thresholds=Thresholds(net_timeout_s=0.5),
        )
        res = checks.check_webmail_signin(d, "v4")
    assert not res.ok and "timed out" in res.detail


def test_signin_page_refused_and_missing_aaaa_fail(box: Settings, ca) -> None:  # noqa: ANN001
    _, ca_file = ca
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    closed_port = s.getsockname()[1]
    s.close()
    d = deps_for(web_box(box, ca_file, https_port=closed_port), resolve=resolve_v4)
    refused = checks.check_webmail_signin(d, "v4")
    no_aaaa = checks.check_webmail_signin(d, "v6")
    assert not refused.ok and "refused" in refused.detail
    assert not no_aaaa.ok and no_aaaa.detail == "webmail.test has no AAAA record"


def test_signin_checks_are_skipped_until_the_host_is_set(box: Settings) -> None:
    assert box.webmail_host == ""
    keys = [k for k, _ in checks.all_checks(deps_for(box))]
    assert not [k for k in keys if "webmail" in k]
    live = [k for k, _ in checks.all_checks(deps_for(replace(box, webmail_host=HOST)))]
    assert "http.webmail.v4" in live and "http.webmail.v6" in live
    assert len(live) == len(set(live))


def test_webmail_host_is_one_environment_setting() -> None:
    assert Settings.from_env({}).webmail_host == ""
    env = {"PYX_OPS_WEBMAIL_HOST": "webmail.example.org"}
    assert Settings.from_env(env).webmail_host == "webmail.example.org"


def test_signin_checks_pause_during_a_maintenance_window() -> None:
    for key in ("http.webmail.v4", "http.webmail.v6"):
        assert key.startswith(checks.MAINTENANCE_SUPPRESSED_PREFIXES)


# --------------------------------------------------------------------------- #
# the two-step lock alert (real schema, read-only)
# --------------------------------------------------------------------------- #


def make_db(
    box: Settings,
    locks: dict[str, datetime | None],
    create_web_tables: bool = True,
    fails: dict[str, tuple[int, datetime]] | None = None,
) -> Path:
    """The live database with one user per key of ``locks`` and a ``web_totp`` row for each
    (``locked_until`` as given), and one per key of ``fails`` with that many wrong codes since
    the given time."""
    from pyexchangeserver.store import (
        create_db_engine,
        create_session_factory,
        init_schema,
        session_scope,
    )
    from pyexchangeserver.store.models import User, WebTotp

    db = Path(str(box.app_env_file.read_text(encoding="utf-8")).split("sqlite:///")[1].split()[0])
    engine = create_db_engine(f"sqlite:///{db}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as s:
        for address, until in locks.items():
            user = User(primary_address=address)
            s.add(user)
            s.flush()
            s.add(
                WebTotp(
                    user_id=user.id,
                    secret="JBSWY3DPEHPK3PXP-never-in-an-alert",
                    locked_until=until,
                    lock_level=1,
                )
            )
        for address, (count, since) in (fails or {}).items():
            user = User(primary_address=address)
            s.add(user)
            s.flush()
            s.add(
                WebTotp(
                    user_id=user.id,
                    secret="JBSWY3DPEHPK3PXP-never-in-an-alert",
                    fail_count=count,
                    fail_window_start=since,
                )
            )
    if not create_web_tables:
        with engine.begin() as conn:
            conn.exec_driver_sql("DROP TABLE web_totp")
    engine.dispose()
    return db


def test_lock_in_the_future_fails_and_names_the_address(box: Settings) -> None:
    make_db(
        box,
        {
            "alice@example.test": NOW + timedelta(minutes=14),
            "bob@example.test": NOW - timedelta(minutes=1),  # expired
            "carol@example.test": None,
        },
    )
    res = checks.check_web_totp_lock(deps_for(box))
    assert not res.ok and res.key == "web.totp_lock" and res.confirm == 1
    assert "alice@example.test" in res.detail and "09:14 UTC" in res.detail
    assert "bob@example.test" not in res.detail and "carol@example.test" not in res.detail
    assert "JBSWY3DPEHPK3PXP" not in res.detail  # never the secret


def test_many_locks_are_summarised(box: Settings) -> None:
    make_db(box, {f"user{i}@example.test": NOW + timedelta(hours=1) for i in range(7)})
    res = checks.check_web_totp_lock(deps_for(box))
    assert not res.ok and "user0@example.test" in res.detail and "and 2 more" in res.detail


def test_lock_in_the_past_or_none_is_ok(box: Settings) -> None:
    make_db(box, {"bob@example.test": NOW - timedelta(seconds=1), "carol@example.test": None})
    res = checks.check_web_totp_lock(deps_for(box))
    assert res.ok and res.detail == "no two-step locks"


def test_half_the_budget_used_slowly_fails_before_any_lock(box: Settings) -> None:
    """Audit A5: a guesser who stays under the lock leaves no lock to see; wrong codes in the
    24-hour window are reported, from the first one (it was the fifth)."""
    make_db(
        box,
        {},
        fails={
            "alice@example.test": (5, NOW - timedelta(hours=20)),
            "bob@example.test": (4, NOW - timedelta(hours=2)),  # reported too (was "not yet")
            "carol@example.test": (9, NOW - timedelta(hours=25)),  # the window is over
        },
    )
    res = checks.check_web_totp_lock(deps_for(box))
    assert not res.ok and res.key == "web.totp_lock" and res.confirm == 1
    assert "alice@example.test (5 since" in res.detail
    assert "bob@example.test (4 since" in res.detail
    assert "carol@example.test" not in res.detail
    assert "wrong two-step codes after a correct password" in res.detail
    assert "JBSWY3DPEHPK3PXP" not in res.detail


def test_a_lock_and_a_guesser_are_both_named(box: Settings) -> None:
    make_db(
        box,
        {"alice@example.test": NOW + timedelta(minutes=14)},
        fails={"bob@example.test": (7, NOW - timedelta(hours=1))},
    )
    res = checks.check_web_totp_lock(deps_for(box))
    assert "locked for alice@example.test" in res.detail and "bob@example.test (7" in res.detail


def test_no_users_with_two_step_is_ok(box: Settings) -> None:
    make_db(box, {})
    assert checks.check_web_totp_lock(deps_for(box)).ok


def test_missing_web_totp_table_is_ok(box: Settings) -> None:
    make_db(box, {"alice@example.test": NOW + timedelta(hours=1)}, create_web_tables=False)
    res = checks.check_web_totp_lock(deps_for(box))
    assert res.ok and "not deployed" in res.detail


def test_lock_check_is_read_only_and_reports_a_missing_database(box: Settings) -> None:
    db = make_db(box, {"alice@example.test": NOW + timedelta(hours=1)})
    before = db.stat().st_mtime_ns, db.read_bytes()
    checks.check_web_totp_lock(deps_for(box))
    assert (db.stat().st_mtime_ns, db.read_bytes()) == before
    db.unlink()
    for sidecar in (Path(f"{db}-wal"), Path(f"{db}-shm")):
        sidecar.unlink(missing_ok=True)
    res = checks.check_web_totp_lock(deps_for(box))
    assert not res.ok and "cannot find the database" in res.detail


def test_lock_check_is_always_registered(box: Settings) -> None:
    assert "web.totp_lock" in [k for k, _ in checks.all_checks(deps_for(box))]


# --------------------------------------------------------------------------- #
# the first wrong code: one alert, at once, not again every run
# --------------------------------------------------------------------------- #

SECRET = "JBSWY3DPEHPK3PXP"  # base32, so the web's own code check runs on it; never in an alert
ALICE = "alice@example.test"
RUN = timedelta(minutes=5)  # the monitor timer
ALERT = "[pyx] ALERT: Webmail two-step lock"
STILL = "[pyx] STILL FAILING: Webmail two-step lock"
OK = "[pyx] OK: Webmail two-step lock"
MonitorAt = Callable[[datetime], list[tuple[str, str]]]  # the ``monitor_at`` fixture


def two_step_users(box: Settings, *addresses: str) -> Path:
    """The live database with a two-step user per address: a valid secret, no wrong code yet."""
    from pyexchangeserver.store import create_db_engine, create_session_factory, session_scope
    from pyexchangeserver.store.models import User, WebTotp

    db = make_db(box, {})
    engine = create_db_engine(f"sqlite:///{db}")
    with session_scope(create_session_factory(engine)) as s:
        for address in addresses:
            user = User(primary_address=address)
            s.add(user)
            s.flush()
            s.add(WebTotp(user_id=user.id, secret=SECRET, enabled_at=NOW - timedelta(days=1)))
    engine.dispose()
    return db


def type_code(db: Path, address: str, at: datetime, right: bool = False) -> str:
    """What the web (``twostep.check_code``) makes of the second-step code ``address`` types at
    ``at`` after a correct password: a wrong one, or with ``right`` the current one. Returns the
    verdict. The monitor then reads what the web really wrote, not a hand-made row."""
    from sqlalchemy import select

    from pyexchangeserver.store import create_db_engine, create_session_factory, session_scope
    from pyexchangeserver.store.models import User, WebTotp
    from pyexchangeserver.web.core import totp
    from pyexchangeserver.web.core.twostep import check_code

    # a wrong code is the code of a step ten ahead: far outside the steps the web accepts
    typed = totp.code_for_step(SECRET, totp.step_at(at) + (0 if right else 10))
    engine = create_db_engine(f"sqlite:///{db}")
    try:
        with session_scope(create_session_factory(engine)) as s:
            user = s.scalars(select(User).where(User.primary_address == address)).one()
            row = s.get(WebTotp, user.id)
            assert row is not None
            return check_code(s, row, typed, at, address).value
    finally:
        engine.dispose()


@pytest.fixture
def monitor_at(box: Settings, monkeypatch: pytest.MonkeyPatch) -> MonitorAt:
    """One real monitor pass at a given time (the check, the alert state machine, the state file,
    the ntfy text) with only the two-step check registered. Returns what it sent: (title, text)."""

    def only_two_step(deps: Deps) -> list[tuple[str, Callable[[], Result]]]:
        return [("web.totp_lock", lambda: checks.check_web_totp_lock(deps))]

    monkeypatch.setattr(checks, "all_checks", only_two_step)
    monkeypatch.setattr(monitor, "all_checks", only_two_step)
    sent: list[tuple[str, str]] = []

    def send(url: str, title: str, message: str, **kw: object) -> bool:
        sent.append((title, message))
        return True

    def run(at: datetime) -> list[tuple[str, str]]:
        before = len(sent)
        deps = Deps(settings=box, secrets=load_secrets(box), now=lambda: at.timestamp())
        monitor.run_once(box, deps, send=send, ping=lambda url, **kw: True)
        return sent[before:]

    return run


def test_one_wrong_code_after_a_correct_password_fails_the_check(box: Settings) -> None:
    """A slow guesser never reaches the lock, so the first wrong code is the alert (it was the
    fifth)."""
    db = two_step_users(box, ALICE, "bob@example.test")
    assert type_code(db, ALICE, NOW - timedelta(minutes=2)) == "wrong"
    res = checks.check_web_totp_lock(deps_for(box))
    assert not res.ok and res.key == "web.totp_lock" and res.confirm == 1
    assert (
        "wrong two-step codes after a correct password for alice@example.test (1 since 08:58 UTC)"
        in res.detail
    )
    assert "bob@example.test" not in res.detail and SECRET not in res.detail


def test_one_wrong_code_alerts_once_and_the_next_runs_say_nothing(
    box: Settings, monitor_at: MonitorAt
) -> None:
    db = two_step_users(box, ALICE)
    assert type_code(db, ALICE, NOW - timedelta(minutes=2)) == "wrong"
    ((title, message),) = monitor_at(NOW)
    assert title == ALERT and "alice@example.test (1 since 08:58 UTC)" in message
    assert SECRET not in message and not re.search(r"\d{6}", message)  # no secret, no code
    for run in range(1, 13):  # the next hour of 5-minute runs: the same wrong code, the same state
        assert monitor_at(NOW + run * RUN) == [], run


def test_a_right_code_ends_the_alert_and_a_later_wrong_code_alerts_again(
    box: Settings, monitor_at: MonitorAt
) -> None:
    db = two_step_users(box, ALICE)
    assert type_code(db, ALICE, NOW - timedelta(minutes=2)) == "wrong"
    assert [t for t, _ in monitor_at(NOW)] == [ALERT]
    assert monitor_at(NOW + RUN) == []
    assert type_code(db, ALICE, NOW + timedelta(minutes=6), right=True) == "accepted"
    assert [t for t, _ in monitor_at(NOW + 2 * RUN)] == [OK]
    assert monitor_at(NOW + 3 * RUN) == []
    later = NOW + timedelta(hours=2)
    assert type_code(db, ALICE, later) == "wrong"  # a new event
    assert [t for t, _ in monitor_at(later + timedelta(minutes=1))] == [ALERT]


def test_an_unanswered_wrong_code_is_reminded_every_six_hours_until_its_window_ends(
    box: Settings, monitor_at: MonitorAt
) -> None:
    """Nobody types a right code: one alert on the first run, the monitor's usual reminder at 6,
    12 and 18 hours, one OK when the 24-hour window is over, and nothing in between or after."""
    db = two_step_users(box, ALICE)
    assert type_code(db, ALICE, NOW) == "wrong"
    sent = [t for run in range(1, 24 * 12 + 4) for t, _ in monitor_at(NOW + run * RUN)]
    assert sent == [ALERT, STILL, STILL, STILL, OK]


def test_a_correct_sign_in_alone_does_not_alert(box: Settings, monitor_at: MonitorAt) -> None:
    """The right password and the right code leave the monitor nothing: no count, no lock."""
    db = two_step_users(box, ALICE)
    assert type_code(db, ALICE, NOW - timedelta(minutes=2), right=True) == "accepted"
    assert type_code(db, ALICE, NOW + timedelta(minutes=1), right=True) == "accepted"
    for run in range(4):
        assert monitor_at(NOW + run * RUN) == [], run
    res = checks.check_web_totp_lock(deps_for(box))
    assert res.ok and res.detail == "no two-step locks"


@pytest.mark.parametrize(
    ("age", "reported"),
    [
        (timedelta(hours=23, minutes=59), True),
        (timedelta(hours=24), False),  # the web starts a new count from here
        (timedelta(days=3), False),
    ],
)
def test_one_wrong_code_counts_only_inside_its_24_hour_window(
    box: Settings, age: timedelta, reported: bool
) -> None:
    make_db(box, {}, fails={ALICE: (1, NOW - age)})
    assert (not checks.check_web_totp_lock(deps_for(box)).ok) is reported


def test_each_wrong_code_shows_in_the_count_on_the_way_to_the_lock(box: Settings) -> None:
    db = two_step_users(box, ALICE)
    for n in range(1, 10):
        assert type_code(db, ALICE, NOW - timedelta(minutes=10 - n)) == "wrong"
        res = checks.check_web_totp_lock(deps_for(box))
        assert not res.ok and f"alice@example.test ({n} since 08:51 UTC)" in res.detail, n
        assert "locked" not in res.detail


def test_the_tenth_wrong_code_locks_and_the_lock_alert_is_what_it_was(box: Settings) -> None:
    db = two_step_users(box, ALICE)
    verdicts = [type_code(db, ALICE, NOW - timedelta(minutes=10 - n)) for n in range(1, 11)]
    assert verdicts == ["wrong"] * 9 + ["locked"]
    res = checks.check_web_totp_lock(deps_for(box))
    assert not res.ok and res.key == "web.totp_lock" and res.confirm == 1
    assert res.detail == (
        "two-step sign-in locked for alice@example.test (until 09:15 UTC): "
        "wrong codes after a correct password"
    )


def test_many_users_with_a_wrong_code_are_summarised(box: Settings) -> None:
    make_db(
        box,
        {},
        fails={f"user{i}@example.test": (1, NOW - timedelta(minutes=i + 1)) for i in range(7)},
    )
    res = checks.check_web_totp_lock(deps_for(box))
    assert not res.ok and "user0@example.test (1 since" in res.detail
    assert "user4@example.test" in res.detail and "user5@example.test" not in res.detail
    assert "and 2 more" in res.detail


def test_the_check_reads_no_secret_and_no_code(
    box: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every column the two-step check touches, caught by SQLite's own authorizer: the secret,
    the recovery-code hashes and the last used step are never among them (the web keeps no typed
    code at all)."""
    db = two_step_users(box, ALICE)
    assert type_code(db, ALICE, NOW - timedelta(minutes=2)) == "wrong"
    reads: set[tuple[str, str]] = set()

    def authorizer(action: int, table: str | None, column: str | None, *_rest: str | None) -> int:
        if action == sqlite3.SQLITE_READ and table is not None:
            reads.add((table, column or ""))
        return sqlite3.SQLITE_OK

    def spying_connect(database: str, **kwargs: Any) -> sqlite3.Connection:
        con = sqlite3.connect(database, **kwargs)
        con.set_authorizer(authorizer)
        return con

    monkeypatch.setattr(
        checks, "sqlite3", types.SimpleNamespace(connect=spying_connect, Error=sqlite3.Error)
    )
    res = checks.check_web_totp_lock(deps_for(box))
    assert ("web_totp", "fail_count") in reads  # the audit sees reads at all
    assert SECRET not in res.detail
    assert {t for t, _ in reads} <= {"web_totp", "user", "sqlite_master"}, reads
    assert {c for t, c in reads if t == "web_totp"} <= {
        "user_id",
        "locked_until",
        "fail_count",
        "fail_window_start",
    }
    assert {c for t, c in reads if t == "user"} <= {"id", "primary_address"}
    assert not {"secret", "recovery_hashes", "last_used_step"} & {c for _, c in reads}
