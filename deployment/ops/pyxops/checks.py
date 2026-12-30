"""The monitor's checks. Each returns a :class:`~pyxops.alerts.Result`; none raises (a crash inside
a check becomes a failing "check crashed" result, see :func:`run_all`).

Everything reaches the outside world through :class:`Deps`, so the tests substitute fakes for the
clock, subprocesses and name resolution, and point the probes at local servers through
:class:`~pyxops.common.Settings` (``https_port`` etc.).

Read-only by construction: the outbound-queue check opens the database with ``mode=ro`` and runs
two SELECTs; nothing here writes to the mail server or its data.
"""

from __future__ import annotations

import json
import os
import socket
import sqlite3
import ssl
import stat
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from http.client import HTTPConnection, HTTPSConnection
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .alerts import Result
from .common import (
    Completed,
    Secrets,
    Settings,
    app_db_path,
    app_env,
    parse_iso,
    read_json,
    run,
)

FAMILIES = {"v4": socket.AF_INET, "v6": socket.AF_INET6}


@dataclass(frozen=True)
class Thresholds:
    cert_days: float = 14.0
    disk_percent: float = 85.0
    queue_stuck_min: float = 120.0
    queue_never_tried_min: float = 10.0
    failed_24h: int = 5
    #: Garbage in the blob store (a deleted message's bytes) that has waited longer than this for
    #: the server's reclaim, which runs within seconds: the reclaimer has stopped, or it fails.
    garbage_wait_min: float = 60.0
    config_stale_h: float = 36.0
    config_missing_grace_h: float = 2.0
    drill_stale_days: float = 9.0
    litestream_sync_age_s: float = 180.0
    litestream_snapshot_age_h: float = 36.0
    net_timeout_s: float = 12.0


def default_resolve(host: str, family: int) -> str | None:
    try:
        infos = socket.getaddrinfo(host, None, family, socket.SOCK_STREAM)
    except OSError:
        return None
    return str(infos[0][4][0]) if infos else None


@dataclass
class Deps:
    settings: Settings
    secrets: Secrets = field(default_factory=Secrets)
    thresholds: Thresholds = field(default_factory=Thresholds)
    now: Callable[[], float] = time.time
    sleep: Callable[[float], None] = time.sleep
    run: Callable[..., Completed] = run
    resolve: Callable[[str, int], str | None] = default_resolve
    #: when the monitor first ran (state file), for "not due yet" graces
    first_seen: float | None = None

    def tls_context(self) -> ssl.SSLContext:
        ctx = ssl.create_default_context(cafile=self.settings.tls_ca_file or None)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        return ctx


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #


def _fail(key: str, label: str, detail: str, confirm: int | None = None) -> Result:
    return Result(key, False, detail, label, confirm)


def _ok(key: str, label: str, detail: str = "") -> Result:
    return Result(key, True, detail, label)


def _describe(exc: BaseException) -> str:
    """A short, secret-free description of a network failure."""
    if isinstance(exc, ssl.SSLCertVerificationError):
        return f"certificate rejected ({exc.verify_message})"
    if isinstance(exc, TimeoutError):
        return "timed out"
    if isinstance(exc, ConnectionRefusedError):
        return "connection refused"
    return f"{type(exc).__name__}: {str(exc)[:80]}"


def _connect(deps: Deps, family_key: str, port: int) -> tuple[socket.socket, str] | str:
    """A TCP connection to the public name over the given family, or an error string."""
    host = deps.settings.public_host
    if not host:
        where = (
            "PYEXCHANGE_HELO_NAME in pyexchange.env"
            if deps.settings.docker
            else "PYX_OPS_PUBLIC_HOST in /etc/pyexchangeserver/ops.env, or finish the setup wizard"
        )
        return f"no public host name is set ({where})"
    ip = deps.resolve(host, FAMILIES[family_key])
    if ip is None:
        return f"{host} has no {'AAAA' if family_key == 'v6' else 'A'} record"
    try:
        sock = socket.create_connection((ip, port), timeout=deps.thresholds.net_timeout_s)
    except OSError as exc:
        return _describe(exc)
    return sock, ip


def _cert_not_after(tls: ssl.SSLSocket) -> float | None:
    cert = tls.getpeercert()
    if not cert or "notAfter" not in cert:
        return None
    return float(ssl.cert_time_to_seconds(str(cert["notAfter"])))


def _days_text(not_after: float, now: float) -> tuple[float, str]:
    days = (not_after - now) / 86400
    date_text = datetime.fromtimestamp(not_after, UTC).strftime("%Y-%m-%d")
    return days, f"{days:.1f} days left (expires {date_text})"


# --------------------------------------------------------------------------- #
# the mail server and its front door
# --------------------------------------------------------------------------- #


def check_service(deps: Deps) -> Result:
    label = "pyexchangeserver service"
    if deps.settings.docker:
        return _check_server_container(deps, label)
    proc = deps.run([deps.settings.systemctl_bin, "is-active", "pyexchangeserver"], timeout=15)
    state = proc.stdout.strip() or proc.stderr.strip() or f"exit {proc.returncode}"
    if proc.ok and state == "active":
        return _ok("service.pyexchange", label, "active")
    return _fail("service.pyexchange", label, f"systemd reports '{state}'")


def _check_server_container(deps: Deps, label: str) -> Result:
    """Docker mode: the server answers on the compose network (a 220 greeting on its own SMTP
    port, the image's own health check), not an ``is-active`` from systemd."""
    key = "service.pyexchange"
    s = deps.settings
    try:
        sock = socket.create_connection(
            (s.server_host, s.server_smtp_port), timeout=deps.thresholds.net_timeout_s
        )
    except OSError as exc:
        return _fail(key, label, f"{s.server_host}:{s.server_smtp_port}: {_describe(exc)}")
    try:
        sock.settimeout(deps.thresholds.net_timeout_s)
        code, text = _read_reply(sock)
        if code != 220:
            return _fail(key, label, f"no 220 greeting (got {text[:40]!r})")
        sock.sendall(b"QUIT\r\n")
        return _ok(key, label, "220 greeting")
    except OSError as exc:
        return _fail(key, label, _describe(exc))
    finally:
        sock.close()


HTTP_CHECKS = {
    "ews": ("GET", "/EWS/Exchange.asmx", 405, "EWS"),
    "eas": ("OPTIONS", "/Microsoft-Server-ActiveSync", 200, "ActiveSync"),
}


def check_http(deps: Deps, which: str, family_key: str) -> Result:
    """EWS answers a bare GET with 405 and ActiveSync an OPTIONS with 200 when the whole chain
    (front door -> app) is up -- the same two probes the deploy smoke test uses."""
    method, path, want, name = HTTP_CHECKS[which]
    key = f"http.{which}.{family_key}"
    label = f"{name} over IP{family_key}"
    conn = _connect(deps, family_key, deps.settings.https_port)
    if isinstance(conn, str):
        return _fail(key, label, conn)
    sock, _ip = conn
    host = deps.settings.public_host
    try:
        tls = deps.tls_context().wrap_socket(sock, server_hostname=host)
        http = HTTPSConnection(
            host, deps.settings.https_port, timeout=deps.thresholds.net_timeout_s
        )
        http.sock = tls
        http.request(method, path, headers={"User-Agent": "pyx-monitor", "Connection": "close"})
        status = http.getresponse().status
        http.close()
    except (OSError, ssl.SSLError, ValueError) as exc:
        sock.close()
        return _fail(key, label, _describe(exc))
    if status == want:
        return _ok(key, label, f"{method} {path} -> {status}")
    return _fail(key, label, f"{method} {path} answered {status}, expected {want}")


def check_webmail_signin(deps: Deps, family_key: str) -> Result:
    """``GET /signin`` on the web UI's public name answers 200 when the whole chain (front door ->
    the web listener) is up. Only run once ``PYX_OPS_WEBMAIL_HOST`` names the host (see
    :func:`all_checks`); a 502 here with EWS/EAS fine means the front door is up and the web UI
    is off or down."""
    host = deps.settings.webmail_host
    key = f"http.webmail.{family_key}"
    label = f"Webmail sign-in page over IP{family_key}"
    ip = deps.resolve(host, FAMILIES[family_key])
    if ip is None:
        return _fail(key, label, f"{host} has no {'AAAA' if family_key == 'v6' else 'A'} record")
    port = deps.settings.https_port
    try:
        sock = socket.create_connection((ip, port), timeout=deps.thresholds.net_timeout_s)
    except OSError as exc:
        return _fail(key, label, _describe(exc))
    try:
        tls = deps.tls_context().wrap_socket(sock, server_hostname=host)
        http = HTTPSConnection(host, port, timeout=deps.thresholds.net_timeout_s)
        http.sock = tls
        http.request("GET", "/signin", headers={"User-Agent": "pyx-monitor", "Connection": "close"})
        status = http.getresponse().status
        http.close()
    except (OSError, ssl.SSLError, ValueError) as exc:
        sock.close()
        return _fail(key, label, _describe(exc))
    if status == 200:
        return _ok(key, label, f"GET /signin -> {status}")
    return _fail(key, label, f"GET /signin answered {status}, expected 200")


def _read_reply(sock: socket.socket) -> tuple[int, str]:
    """One (possibly multi-line) SMTP reply -> (code, full text)."""
    data = b""
    while True:
        chunk = sock.recv(4096)
        if not chunk:
            break
        data += chunk
        lines = data.split(b"\r\n")
        last = next((ln for ln in reversed(lines[:-1]) if ln), b"")
        if data.endswith(b"\r\n") and len(last) >= 4 and last[3:4] == b" ":
            break
        if len(data) > 65536:
            break
    text = data.decode("latin-1", "replace")
    try:
        return int(text[:3]), text
    except ValueError:
        return 0, text


def check_smtp_banner(deps: Deps, family_key: str) -> Result:
    key = f"smtp.banner.{family_key}"
    label = f"SMTP port 25 over IP{family_key}"
    conn = _connect(deps, family_key, deps.settings.smtp_port)
    if isinstance(conn, str):
        return _fail(key, label, conn)
    sock, _ip = conn
    try:
        sock.settimeout(deps.thresholds.net_timeout_s)
        code, text = _read_reply(sock)
        if code != 220:
            return _fail(key, label, f"no 220 banner (got {text[:40]!r})")
        sock.sendall(b"QUIT\r\n")
        return _ok(key, label, "220 banner")
    except OSError as exc:
        return _fail(key, label, _describe(exc))
    finally:
        sock.close()


def check_cert_https(deps: Deps) -> Result:
    key, label = "tls.https", "TLS certificate on 443"
    conn = _connect(deps, "v4", deps.settings.https_port)
    if isinstance(conn, str):
        return _fail(key, label, conn, confirm=2)
    sock, _ip = conn
    try:
        tls = deps.tls_context().wrap_socket(sock, server_hostname=deps.settings.public_host)
        not_after = _cert_not_after(tls)
        tls.close()
    except (OSError, ssl.SSLError) as exc:
        sock.close()
        return _fail(key, label, _describe(exc), confirm=2)
    return _cert_result(
        deps, key, label, not_after, hint="check the certificate renewal (docs/operations.md)"
    )


def check_cert_smtp(deps: Deps, port: int, key: str, label: str) -> Result:
    """STARTTLS on 25 / 587: the certificate the server really serves there. The server loads a
    renewed pair by itself within the hour, so one with few days left means that no newer pair
    could be loaded, and a restart does not help: with a damaged pair on the disk it would keep
    the server from coming up again."""
    conn = _connect(deps, "v4", port)
    if isinstance(conn, str):
        return _fail(key, label, conn, confirm=2)
    sock, _ip = conn
    try:
        sock.settimeout(deps.thresholds.net_timeout_s)
        code, text = _read_reply(sock)
        if code != 220:
            return _fail(key, label, f"no 220 banner (got {text[:40]!r})", confirm=2)
        sock.sendall(b"EHLO pyx-monitor.invalid\r\n")
        code, text = _read_reply(sock)
        if code != 250 or "STARTTLS" not in text.upper():
            return _fail(key, label, "STARTTLS is not offered", confirm=2)
        sock.sendall(b"STARTTLS\r\n")
        code, text = _read_reply(sock)
        if code != 220:
            return _fail(key, label, f"STARTTLS refused ({text[:40]!r})", confirm=2)
        tls = deps.tls_context().wrap_socket(sock, server_hostname=deps.settings.public_host)
        not_after = _cert_not_after(tls)
        tls.close()
    except (OSError, ssl.SSLError) as exc:
        sock.close()
        return _fail(key, label, _describe(exc), confirm=2)
    return _cert_result(
        deps,
        key,
        label,
        not_after,
        hint=(
            "the server loads a renewed certificate by itself, so either none was renewed or the "
            "new one cannot be loaded: look for TLS in its log, and check the certificate files "
            "before any restart (docs/operations.md, section 8)"
        ),
    )


#: The server starts renewing with this many days left (``acme.RENEW_WHEN_DAYS_LEFT``). A renewal
#: that is failing matters from then on, long before the certificate itself is close to expiring.
#: (Before that it may only want one more name. A damaged stored pair matters at any time.)
RENEWAL_WINDOW_DAYS = 30.0
MAX_RENEWAL_RECORD_BYTES = 4096


def renewal_status_path(settings: Settings) -> Path | None:
    """Where the server's daily renewal writes its record (``<state dir>/tls/renewal.json``); the
    state directory comes from the server's env file. ``None`` when that is not set."""
    state = app_env(settings).get("PYEXCHANGE_STATE_DIR", "")
    return Path(state) / "tls" / "renewal.json" if state else None


def renewal_failure(settings: Settings) -> tuple[str, bool] | None:
    """What the server's renewal last failed with, as one safe line, and whether a server started
    now would fail with the stored certificate; ``None`` when there is no record, the last one was
    fine, or it cannot be read. The file is written by the sandboxed server and read here as root: a
    link or anything but a small regular file is ignored."""
    path = renewal_status_path(settings)
    if path is None:
        return None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        raw = os.read(fd, MAX_RENEWAL_RECORD_BYTES + 1)
    except OSError:
        return None
    finally:
        os.close(fd)
    try:
        record = json.loads(raw[:MAX_RENEWAL_RECORD_BYTES].decode("utf-8", "replace"))
    except ValueError:
        return None
    if not isinstance(record, dict) or record.get("ok") is not False:
        return None
    error = "".join(c if " " <= c < "\x7f" else "?" for c in str(record.get("error", "")))[:160]
    failures = record.get("failures")
    tries = f", {failures} tries" if isinstance(failures, int) else ""
    said = f"the server's certificate renewal is failing{tries}: {error or 'no reason given'}"
    damaged = record.get("damaged") is True
    if damaged:
        said += (
            "; do not restart the server: the stored certificate is damaged or gone, and it would "
            "not start (docs/operations.md, section 8)"
        )
    return said, damaged


def _cert_result(deps: Deps, key: str, label: str, not_after: float | None, hint: str) -> Result:
    if not_after is None:
        return _fail(key, label, "the server presented no readable certificate", confirm=2)
    days, text = _days_text(not_after, deps.now())
    failing, damaged = renewal_failure(deps.settings) or ("", False)
    if days < deps.thresholds.cert_days:
        extra = f"; {failing}" if failing else ""
        return _fail(key, label, f"{text}; {hint}{extra}", confirm=1)
    if failing and (damaged or days < RENEWAL_WINDOW_DAYS):
        return _fail(key, label, f"{text}; {failing}", confirm=1)
    return _ok(key, label, text)


# --------------------------------------------------------------------------- #
# queue and disk
# --------------------------------------------------------------------------- #


def _age_min(created: str, now: float) -> float:
    ts = parse_iso(created.replace(" ", "T"))
    return 0.0 if ts is None else max((now - ts.timestamp()) / 60, 0.0)


def check_queue(deps: Deps) -> Result:
    """Outbound mail waiting too long, never even attempted, or failing in bulk."""
    key, label = "queue.outbound", "Outbound mail queue"
    db = app_db_path(deps.settings)
    if db is None or not db.exists():
        return _fail(key, label, "cannot find the database to read the queue", confirm=2)
    t = deps.thresholds
    now = deps.now()
    cutoff = datetime.fromtimestamp(now - 86400, UTC).strftime("%Y-%m-%d %H:%M:%S")
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
        try:
            # 'composing' is a rule's forward, redirect or reply that a delivery recorded and nobody
            # has composed yet: mail the relay's next pass composes, so
            # one that stays that way is mail the relay is not getting to, as a queued one is.
            queued, oldest = con.execute(
                "SELECT COUNT(*), MIN(created_at) FROM outbound_message "
                "WHERE state IN ('queued','sending','composing')"
            ).fetchone()
            untried_oldest = con.execute(
                "SELECT MIN(created_at) FROM outbound_message "
                "WHERE state IN ('queued','composing') AND attempts = 0"
            ).fetchone()[0]
            failed = con.execute(
                "SELECT COUNT(*) FROM outbound_message WHERE state = 'failed' AND created_at >= ?",
                (cutoff,),
            ).fetchone()[0]
        finally:
            con.close()
    except sqlite3.Error as exc:
        return _fail(key, label, f"cannot read the queue ({type(exc).__name__})", confirm=2)
    problems: list[str] = []
    if untried_oldest and _age_min(untried_oldest, now) > t.queue_never_tried_min:
        problems.append(
            f"mail untouched for {_age_min(untried_oldest, now):.0f} min "
            "(the relay is not picking it up)"
        )
    if oldest and _age_min(oldest, now) > t.queue_stuck_min:
        problems.append(f"{queued} queued, oldest {_age_min(oldest, now):.0f} min")
    if failed >= t.failed_24h:
        problems.append(f"{failed} sends failed in 24 h")
    if problems:
        return _fail(key, label, "; ".join(problems), confirm=1)
    return _ok(key, label, f"{queued} queued, {failed} failed in 24 h")


#: ``(table, column)`` of the three places a blob is referred to from. The application's own list
#: is ``pyexchangeserver.store.blobtriggers.REFERENCES``; the monitor is installed apart from the
#: application and imports none of it, so ``tests/ops/test_ops_blob_garbage.py`` pins the two (and
#: the SQL below against ``blobstore.garbage_state``'s answer) together.
BLOB_REFERENCES = (
    ("item", "mime_body_id"),
    ("attachment", "blob_id"),
    ("outbound_message", "body_id"),
)


def _referred(blob_id: str) -> str:
    return " OR ".join(
        f"EXISTS (SELECT 1 FROM {table} WHERE {column} = {blob_id})"
        for table, column in BLOB_REFERENCES
    )


#: The garbage a reclaim would delete: counted at zero, referred to by no row. How many, their
#: bytes, and since when the oldest (``garbage_since``: the moment its count reached zero, which the
#: database stamps, so it is known when the reclaimer is what has stopped).
_GARBAGE_WAITING = (
    "SELECT count(*), COALESCE(sum(size), 0), min(garbage_since) FROM blob b "
    f"WHERE b.refs = 0 AND NOT ({_referred('b.id')})"
)
#: What a reclaim skips and never deletes: counted at zero, and a row refers to it (a wrong count).
_GARBAGE_SKIPPED = f"SELECT count(*) FROM blob b WHERE b.refs = 0 AND ({_referred('b.id')})"


def check_blob_garbage(deps: Deps) -> Result:
    """The blob store's garbage is being reclaimed.

    A blob whose last reference goes is deleted by the server's reclaim within a pass of its relay
    loop (seconds); two things can go wrong, and both are read from the database, not from the
    server's word:

    * **garbage that has waited longer than an hour** (``Thresholds.garbage_wait_min``) for the
      reclaim: the reclaimer has stopped (the relay's loop, a crash loop) or fails every pass. Its
      age is the oldest ``garbage_since`` the database stamped when a count reached zero;
    * **a blob counted at zero that a row refers to** (a wrong count: the reclaim skips it and never
      deletes it, the foreign keys would refuse). Alerted at once: ``pyexchange-admin repair-blobs``
      recounts it.

    Read only (``mode=ro``, three SELECTs on the partial index of the garbage). A database without
    the blob store (the migration has not run) has none. A ``blob`` table without ``garbage_since``
    cannot exist -- migration M1 makes the column with the table, and M1 had never run on a live
    database when the column was added to it -- so it is not judged by halves: the SELECT fails and
    the check says that it cannot read the blob store.
    """
    key, label = "blobs.garbage", "Blob store garbage"
    db = app_db_path(deps.settings)
    if db is None or not db.exists():
        return _fail(key, label, "cannot find the database to read the blob store", confirm=2)
    t = deps.thresholds
    now = deps.now()
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
        try:
            if not con.execute("PRAGMA table_info(blob)").fetchall():
                return _ok(key, label, "no blob store yet (the migration has not run)")
            waiting, size, oldest = con.execute(_GARBAGE_WAITING).fetchone()
            skipped = con.execute(_GARBAGE_SKIPPED).fetchone()[0]
        finally:
            con.close()
    except sqlite3.Error as exc:
        return _fail(key, label, f"cannot read the blob store ({type(exc).__name__})", confirm=2)
    problems: list[str] = []
    if skipped:
        problems.append(
            f"{skipped} blob{'s' if skipped != 1 else ''} count no reference and a row refers to "
            "them (a wrong count; the reclaim leaves them alone): pyexchange-admin repair-blobs"
        )
    waited = 0.0 if oldest is None else now - float(oldest)
    if waiting and waited > t.garbage_wait_min * 60:
        problems.append(
            f"{waiting} blob{'s' if waiting != 1 else ''} ({size / 2**20:.1f} MiB) of deleted "
            f"mail waited {waited / 60:.0f} min for the reclaim (it runs within seconds): the "
            f"server's reclaim has stopped or fails; {deps.settings.logs_hint} | grep reclaim"
        )
    if problems:
        return _fail(key, label, "; ".join(problems), confirm=1)
    if not waiting:
        return _ok(key, label, "no garbage")
    return _ok(key, label, f"{waiting} blobs ({size / 2**20:.1f} MiB) waiting {waited:.0f} s")


MAX_LOCKED_NAMED = 5
#: Wrong two-step codes (after a correct password) within the app's 24-hour counting window that
#: the monitor reports before a lock does: the first one (it was the fifth, half of the app's
#: budget of 10 in ``twostep.py``). Someone who knows the password and guesses slowly never reaches
#: the lock, and the lock stays as it is (a longer window would lock the owner out for typos): this
#: alert is how a guesser shows.
GUESSING_ALERT = 1
GUESSING_WINDOW_SECONDS = 24 * 3600


def check_web_totp_lock(deps: Deps) -> Result:
    """A user whose web two-step sign-in is locked (10 wrong codes in 24 hours: someone who knows
    the password is guessing codes, or the owner fat-fingered), or who has had a wrong code inside
    that window and no right code since (the first one is enough). Names the addresses, never a
    secret or a code. A database without the ``web_totp`` table (the web UI never deployed, or the
    code rolled back past it) has nothing to lock: that is fine.

    One failing result per run while it lasts; ``alerts.step`` turns it into ONE alert (the first
    run: ``confirm=1``), a reminder every 6 hours, and an OK once a right code resets the count or
    the window is over, so the same wrong code is not alerted again on every 5-minute run. A wrong
    code followed by a right one before the next run is reset by the web and never seen."""
    key, label = "web.totp_lock", "Webmail two-step lock"
    db = app_db_path(deps.settings)
    if db is None or not db.exists():
        return _fail(key, label, "cannot find the database to read the two-step locks", confirm=2)
    now = deps.now()
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
        try:
            if (
                con.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'web_totp'"
                ).fetchone()
                is None
            ):
                return _ok(key, label, "the web UI has no two-step table (not deployed)")
            rows = con.execute(
                "SELECT u.primary_address, t.locked_until, t.fail_count, t.fail_window_start "
                'FROM web_totp t JOIN "user" u ON u.id = t.user_id '
                "WHERE t.locked_until IS NOT NULL OR t.fail_count >= ? "
                "ORDER BY u.primary_address",
                (GUESSING_ALERT,),
            ).fetchall()
        finally:
            con.close()
    except sqlite3.Error as exc:
        return _fail(
            key, label, f"cannot read the two-step locks ({type(exc).__name__})", confirm=2
        )
    locked: list[str] = []
    guessed: list[str] = []
    for address, until_text, fail_count, window_text in rows:
        until = parse_iso(str(until_text).replace(" ", "T")) if until_text else None
        if until is not None and until.timestamp() > now:
            locked.append(f"{address} (until {until:%H:%M} UTC)")
            continue
        started = parse_iso(str(window_text).replace(" ", "T")) if window_text else None
        if (
            fail_count >= GUESSING_ALERT
            and started is not None
            and started.timestamp() + GUESSING_WINDOW_SECONDS > now
        ):
            guessed.append(f"{address} ({fail_count} since {started:%H:%M} UTC)")
    if not locked and not guessed:
        return _ok(key, label, "no two-step locks")
    problems: list[str] = []
    if locked:
        shown = ", ".join(locked[:MAX_LOCKED_NAMED])
        more = (
            f" and {len(locked) - MAX_LOCKED_NAMED} more" if len(locked) > MAX_LOCKED_NAMED else ""
        )
        problems.append(
            f"two-step sign-in locked for {shown}{more}: wrong codes after a correct password"
        )
    if guessed:
        shown = ", ".join(guessed[:MAX_LOCKED_NAMED])
        more = (
            f" and {len(guessed) - MAX_LOCKED_NAMED} more"
            if len(guessed) > MAX_LOCKED_NAMED
            else ""
        )
        problems.append(f"wrong two-step codes after a correct password for {shown}{more}")
    return _fail(key, label, "; ".join(problems), confirm=1)


def check_disk(deps: Deps) -> Result:
    key, label = "disk.root", "Disk space on /"
    try:
        st = os.statvfs(deps.settings.disk_path)
    except OSError as exc:
        return _fail(key, label, _describe(exc))
    used = (st.f_blocks - st.f_bfree) * st.f_frsize
    avail = st.f_bavail * st.f_frsize
    pct = 100.0 * used / (used + avail) if used + avail else 0.0
    text = f"{pct:.0f}% used, {avail / 2**30:.1f} GiB free"
    if pct >= deps.thresholds.disk_percent:
        return _fail(key, label, f"{text} (limit {deps.thresholds.disk_percent:.0f}%)", confirm=1)
    return _ok(key, label, text)


# --------------------------------------------------------------------------- #
# Litestream and the timer jobs
# --------------------------------------------------------------------------- #


def check_litestream_service(deps: Deps) -> Result:
    key, label = "litestream.service", "Litestream service"
    proc = deps.run([deps.settings.systemctl_bin, "is-active", "litestream"], timeout=15)
    state = proc.stdout.strip() or f"exit {proc.returncode}"
    if proc.ok and state == "active":
        return _ok(key, label, "active")
    return _fail(key, label, f"systemd reports '{state}' (backups are not replicating)")


def _json_from(text: str) -> Any:
    """The first JSON document in command output (litestream may log before it)."""
    decoder = json.JSONDecoder()
    for i, ch in enumerate(text):
        if ch in "[{" and (i == 0 or text[i - 1] == "\n"):
            try:
                return decoder.raw_decode(text[i:])[0]
            except ValueError:
                continue
    return None


def _litestream(deps: Deps, *args: str) -> Completed:
    return deps.run(
        [deps.settings.litestream_bin, *args],
        timeout=45,
        env=deps.secrets.litestream_env(database=deps.settings.database),
    )


def _txid(value: object) -> int | None:
    try:
        return int(str(value), 16)
    except ValueError:
        return None


#: How long the sync check gives Litestream to upload the transaction it saw locally before calling
#: the replica behind (it uploads about once a second).
LITESTREAM_CATCH_UP_S = 5.0


def check_litestream_sync(deps: Deps) -> Result:
    """The daemon is replicating, synced within the last 3 minutes, and the replica's newest
    transaction is not behind the local one (the 0.5 way: control-socket ``list`` for liveness,
    ``status`` for the local position, ``ltx -level 0`` for the replica's)."""
    key, label = "litestream.sync", "Litestream replication"
    s = deps.settings
    db = app_db_path(s)
    listed = _litestream(deps, "list", "-json", "-socket", str(s.litestream_socket))
    data = _json_from(listed.stdout) if listed.ok else None
    dbs = data.get("databases") if isinstance(data, dict) else None
    if not isinstance(dbs, list) or not dbs:
        return _fail(key, label, "the daemon's control socket does not answer")
    entry = next((d for d in dbs if db is not None and d.get("path") == str(db)), dbs[0])
    if entry.get("status") != "replicating":
        return _fail(key, label, f"status is '{entry.get('status')}', not 'replicating'")
    last = parse_iso(str(entry.get("last_sync_at", "")))
    if last is None:
        return _fail(key, label, "the daemon reports no sync time")
    age = deps.now() - last.timestamp()
    if age > deps.thresholds.litestream_sync_age_s:
        return _fail(key, label, f"last sync {age:.0f} s ago")
    # position: local first, replica second, so a transaction committed in between is not "lag"
    status = _litestream(deps, "status", "-json", "-config", str(s.litestream_config))
    sdata = _json_from(status.stdout) if status.ok else None
    local = None
    if isinstance(sdata, list) and sdata:
        local = _txid(sdata[0].get("local_txid"))
    if local is None:
        return _fail(key, label, "cannot read the local replication position")

    def replica() -> int | None:
        ltx = _litestream(
            deps, "ltx", "-level", "0", "-json", "-config", str(s.litestream_config), str(db or "")
        )
        ldata = _json_from(ltx.stdout) if ltx.ok else None
        if not isinstance(ldata, list):
            return None
        return max((_txid(f.get("max_txid")) or 0 for f in ldata), default=0)

    remote = replica()
    if remote is None:
        return _fail(key, label, "cannot list the replica (bucket unreachable or key rejected?)")
    if remote < local:
        # Litestream uploads about once a second, so the newest local transaction may still be on
        # its way: look again once, and call it lag only if the replica has not reached the
        # position read before (a busy server's newer transactions do not move the target).
        deps.sleep(LITESTREAM_CATCH_UP_S)
        remote = replica()
        if remote is None:
            return _fail(
                key, label, "cannot list the replica (bucket unreachable or key rejected?)"
            )
        if remote < local:
            return _fail(key, label, f"replica is behind (local txid {local}, replica {remote})")
    return _ok(key, label, f"synced {age:.0f} s ago, txid {remote}")


def check_litestream_snapshot(deps: Deps) -> Result:
    """A full snapshot is taken every 24 h; none for 36 h means compaction/retention is stuck."""
    key, label = "litestream.snapshot", "Litestream daily snapshot"
    s = deps.settings
    db = app_db_path(s)
    ltx = _litestream(
        deps, "ltx", "-level", "9", "-json", "-config", str(s.litestream_config), str(db or "")
    )
    data = _json_from(ltx.stdout) if ltx.ok else None
    if not isinstance(data, list):
        return _fail(key, label, "cannot list the replica's snapshots", confirm=2)
    stamps = [t for f in data if (t := parse_iso(str(f.get("timestamp", "")))) is not None]
    if not stamps:
        return _fail(key, label, "the replica has no snapshot", confirm=2)
    age_h = (deps.now() - max(stamps).timestamp()) / 3600
    if age_h > deps.thresholds.litestream_snapshot_age_h:
        return _fail(key, label, f"newest snapshot is {age_h:.0f} h old", confirm=1)
    return _ok(key, label, f"newest snapshot {age_h:.0f} h old")


def check_job(
    deps: Deps, name: str, key: str, label: str, max_age_s: float, grace_s: float
) -> Result:
    """A timer job (config backup, restore drill) succeeded recently: ``<state_dir>/<name>.json``
    holds its last success. Never having run is tolerated for ``grace_s`` after the monitor first
    ran (the install runs each job once, the grace covers a slow first run)."""
    record = read_json(deps.settings.state_dir / f"{name}.json")
    now = deps.now()
    ok_at = parse_iso(str(record.get("last_success", ""))) if isinstance(record, dict) else None
    if ok_at is None:
        if deps.first_seen is not None and now - deps.first_seen < grace_s:
            return _ok(key, label, "not run yet (within the install grace period)")
        failed = isinstance(record, dict) and record.get("ok") is False
        return _fail(
            key,
            label,
            "has never succeeded" + (" (the last run failed)" if failed else ""),
            confirm=1,
        )
    age = now - ok_at.timestamp()
    if age > max_age_s:
        failed = isinstance(record, dict) and record.get("ok") is False
        return _fail(
            key,
            label,
            f"last success {age / 3600:.0f} h ago" + (" (the last run failed)" if failed else ""),
            confirm=1,
        )
    return _ok(key, label, f"last success {age / 3600:.0f} h ago")


def check_container(deps: Deps, name: str) -> Result:
    key, label = f"container.{name}", f"Container {name}"
    proc = deps.run(
        [
            deps.settings.docker_bin,
            "inspect",
            "-f",
            "{{.State.Running}}|{{if .State.Health}}{{.State.Health.Status}}{{end}}",
            name,
        ],
        timeout=20,
    )
    if not proc.ok:
        return _fail(key, label, "docker cannot find it (not running?)")
    running, _, health = proc.stdout.strip().partition("|")
    if running != "true":
        return _fail(key, label, "not running")
    if health == "unhealthy":
        return _fail(key, label, "running but unhealthy")
    return _ok(key, label, f"running{' (' + health + ')' if health else ''}")


def _rspamd_ping(deps: Deps) -> Result:
    """Docker mode: rspamd's ``GET /ping`` answers ``pong`` (no Docker socket in this container)."""
    key, label = "container.rspamd", "rspamd"
    url = urlsplit(deps.settings.rspamd_url)
    if url.scheme not in ("http", "https") or not url.hostname:
        return _fail(key, label, "PYEXCHANGE_RSPAMD_URL is not an http(s) URL")
    timeout = deps.thresholds.net_timeout_s
    try:
        if url.scheme == "https":
            conn: HTTPConnection = HTTPSConnection(
                url.hostname, url.port, timeout=timeout, context=deps.tls_context()
            )
        else:
            conn = HTTPConnection(url.hostname, url.port, timeout=timeout)
        try:
            conn.request("GET", f"{url.path.rstrip('/')}/ping", headers={"Connection": "close"})
            resp = conn.getresponse()
            body = resp.read(64).decode("latin-1", "replace").strip()
        finally:
            conn.close()
    except (OSError, ssl.SSLError, ValueError) as exc:
        return _fail(key, label, _describe(exc))
    if resp.status == 200 and body == "pong":
        return _ok(key, label, "answers pong")
    return _fail(key, label, f"GET /ping answered {resp.status} {body[:20]!r}, expected pong")


def _redis_ping(deps: Deps) -> Result:
    """Docker mode: Redis answers ``PING`` with ``+PONG`` (rspamd's statistics live there)."""
    key, label = "container.rspamd-redis", "rspamd Redis"
    s = deps.settings
    try:
        with socket.create_connection(
            (s.redis_container, s.redis_port), timeout=deps.thresholds.net_timeout_s
        ) as sock:
            sock.settimeout(deps.thresholds.net_timeout_s)
            sock.sendall(b"PING\r\n")
            reply = sock.recv(64)
    except OSError as exc:
        return _fail(key, label, _describe(exc))
    if reply.startswith(b"+PONG"):
        return _ok(key, label, "answers PONG")
    return _fail(key, label, f"PING answered {reply[:20]!r}, expected +PONG")


# --------------------------------------------------------------------------- #
# the list
# --------------------------------------------------------------------------- #

#: Checks switched off while a deploy has the maintenance window open.
MAINTENANCE_SUPPRESSED_PREFIXES = ("service.", "http.", "smtp.", "tls.smtp")


def ip_families(settings: Settings) -> tuple[str, ...]:
    """The address families the public checks use (``PYX_OPS_IP_FAMILIES``, words ``v4``/``v6``).
    Both by default on a host install; IPv4 only under Docker, where a rootless host cannot pass
    IPv6 to the container (docs/install-docker.md, section 3), so a name with no AAAA record is not
    an alert there unless IPv6 is turned on."""
    chosen = tuple(f for f in settings.ip_families.split() if f in FAMILIES)
    return chosen or ("v4",)


def all_checks(deps: Deps) -> list[tuple[str, Callable[[], Result]]]:
    families = ip_families(deps.settings)
    t = deps.thresholds
    s = deps.settings
    docker = s.docker
    # docker mode: the backup checks exist only when the S3 settings are present
    backup = not docker or deps.secrets.backup_configured
    checks: list[tuple[str, Callable[[], Result]]] = [
        ("service.pyexchange", lambda: check_service(deps)),
    ]
    for fam in families:
        checks.append((f"http.ews.{fam}", lambda f=fam: check_http(deps, "ews", f)))
        checks.append((f"http.eas.{fam}", lambda f=fam: check_http(deps, "eas", f)))
    for fam in families:
        checks.append((f"smtp.banner.{fam}", lambda f=fam: check_smtp_banner(deps, f)))
    checks += [
        ("tls.https", lambda: check_cert_https(deps)),
        (
            "tls.smtp25",
            lambda: check_cert_smtp(deps, s.smtp_port, "tls.smtp25", "TLS certificate on SMTP 25"),
        ),
        (
            "tls.smtp587",
            lambda: check_cert_smtp(
                deps, s.submission_port, "tls.smtp587", "TLS certificate on submission 587"
            ),
        ),
        ("queue.outbound", lambda: check_queue(deps)),
        ("blobs.garbage", lambda: check_blob_garbage(deps)),
        ("disk.root", lambda: check_disk(deps)),
    ]
    if not docker:  # a Docker install has no Litestream service: its sync check asks the socket
        checks.append(("litestream.service", lambda: check_litestream_service(deps)))
    if backup:
        checks += [
            ("litestream.sync", lambda: check_litestream_sync(deps)),
            ("litestream.snapshot", lambda: check_litestream_snapshot(deps)),
        ]
    if not docker:  # the config bundle is a host install's (a Docker install is one volume)
        checks.append(
            (
                "backup.config",
                lambda: check_job(
                    deps,
                    "last_config_backup",
                    "backup.config",
                    "Nightly config backup",
                    t.config_stale_h * 3600,
                    t.config_missing_grace_h * 3600,
                ),
            )
        )
    if backup:
        checks.append(
            (
                "backup.drill",
                lambda: check_job(
                    deps,
                    "last_restore_drill",
                    "backup.drill",
                    "Weekly restore drill",
                    t.drill_stale_days * 86400,
                    t.drill_stale_days * 86400,
                ),
            )
        )
    if not docker:
        checks += [
            ("container.rspamd", lambda: check_container(deps, "rspamd")),
            ("container.rspamd-redis", lambda: check_container(deps, "rspamd-redis")),
        ]
    elif s.rspamd_url:
        checks += [
            ("container.rspamd", lambda: _rspamd_ping(deps)),
            ("container.rspamd-redis", lambda: _redis_ping(deps)),
        ]
    checks.append(("web.totp_lock", lambda: check_web_totp_lock(deps)))
    if s.front_door_container and not docker:  # a reverse proxy in Docker in front of the server
        checks.append(
            (
                f"container.{s.front_door_container}",
                lambda: check_container(deps, s.front_door_container),
            )
        )
    if s.webmail_host:  # off (not listed, so never failing) until the web UI is live
        for fam in families:
            checks.append((f"http.webmail.{fam}", lambda f=fam: check_webmail_signin(deps, f)))
    return checks


def run_all(
    deps: Deps,
    log: Callable[[str], None] | None = None,
    skip: Callable[[str], bool] | None = None,
    workers: int = 8,
) -> list[Result]:
    """Run every check not skipped, concurrently (they are independent and almost all wait on the
    network, so a dead link costs one timeout, not nine in a row -- a monitor killed by systemd's
    start timeout before it could alert would be the worst failure mode). Results keep the registry
    order. A check that raises is a failing result, not a crashed run."""
    wanted = [(key, fn) for key, fn in all_checks(deps) if skip is None or not skip(key)]

    def one(key: str, fn: Callable[[], Result]) -> Result:
        try:
            return fn()
        except Exception as exc:  # keep the other checks running
            if log:
                log(f"check {key} crashed: {type(exc).__name__}")
            return Result(key, False, f"the check itself crashed ({type(exc).__name__})", key, 2)

    with ThreadPoolExecutor(max_workers=max(workers, 1)) as pool:
        futures = [pool.submit(one, key, fn) for key, fn in wanted]
        return [f.result() for f in futures]
