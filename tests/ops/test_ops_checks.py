"""The monitor's individual checks, against local fakes (TLS servers via trustme, scripted
subprocess output, a real SQLite file with the real schema)."""

from __future__ import annotations

import http.server
import json
import os
import socket
import ssl
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import trustme

from pyxops import checks
from pyxops.checks import Deps, Thresholds
from pyxops.common import Completed, Settings, atomic_write_json

NOW = datetime(2026, 10, 16, 12, 0, tzinfo=UTC).timestamp()
HOST = "mail.test"


def deps_for(box: Settings, **kw: object) -> Deps:
    d = Deps(settings=box, now=lambda: NOW)
    for k, v in kw.items():
        setattr(d, k, v)
    return d


# --------------------------------------------------------------------------- #
# network: HTTPS (EWS / EAS), SMTP banner, STARTTLS certificate expiry
# --------------------------------------------------------------------------- #


@dataclass
class Tls:
    ca_file: Path
    https_port: int
    smtp_port: int
    sub_port: int


def make_server_ctx(ca: trustme.CA, not_after: datetime | None) -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ca.issue_cert(HOST, not_after=not_after).configure_cert(ctx)
    return ctx


class SmtpFake(threading.Thread):
    """EHLO -> STARTTLS -> TLS. `mode` shapes the failure modes the checks must report."""

    def __init__(self, ctx: ssl.SSLContext, family: int = socket.AF_INET, mode: str = "ok") -> None:
        super().__init__(daemon=True)
        self.sock = socket.socket(family)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("::1" if family == socket.AF_INET6 else "127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        self.ctx, self.mode, self._halt = ctx, mode, False

    def run(self) -> None:
        self.sock.settimeout(0.2)
        while not self._halt:
            try:
                conn, _ = self.sock.accept()
            except (TimeoutError, OSError):
                continue
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _line(self, conn: socket.socket) -> bytes:
        data = b""
        while not data.endswith(b"\r\n"):
            chunk = conn.recv(1)
            if not chunk:
                break
            data += chunk
        return data

    def _serve(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(5)
            if self.mode == "no-banner":
                conn.sendall(b"554 no service\r\n")
                return
            conn.sendall(b"220 mail.test ESMTP\r\n")
            while True:
                line = self._line(conn).upper()
                if not line:
                    return
                if line.startswith(b"EHLO"):
                    if self.mode == "no-starttls":
                        conn.sendall(b"250-mail.test\r\n250 8BITMIME\r\n")
                    else:
                        conn.sendall(b"250-mail.test\r\n250-STARTTLS\r\n250 8BITMIME\r\n")
                elif line.startswith(b"STARTTLS"):
                    conn.sendall(b"220 ready\r\n")
                    tls = self.ctx.wrap_socket(conn, server_side=True)
                    tls.recv(1)
                    return
                elif line.startswith(b"QUIT"):
                    conn.sendall(b"221 bye\r\n")
                    return
        except (OSError, ssl.SSLError):
            pass
        finally:
            conn.close()

    def close(self) -> None:
        self._halt = True
        self.join(2)
        self.sock.close()


@contextmanager
def https_server(
    ctx: ssl.SSLContext, family: int = socket.AF_INET, ews: int = 405, eas: int = 200
) -> Iterator[int]:
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            code = ews if self.path == "/EWS/Exchange.asmx" else 404
            self.send_response(code)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_OPTIONS(self) -> None:
            code = eas if self.path == "/Microsoft-Server-ActiveSync" else 404
            self.send_response(code)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:
            pass

    class Srv(http.server.ThreadingHTTPServer):
        address_family = family

    srv = Srv(("::1" if family == socket.AF_INET6 else "127.0.0.1", 0), H)
    srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield srv.server_address[1]
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.fixture(scope="module")
def ca(tmp_path_factory: pytest.TempPathFactory) -> tuple[trustme.CA, Path]:
    authority = trustme.CA()
    path = tmp_path_factory.mktemp("ca") / "ca.pem"
    authority.cert_pem.write_to_path(str(path))
    return authority, path


def net_box(box: Settings, ca_file: Path, **ports: int) -> Settings:
    return replace(box, public_host=HOST, tls_ca_file=str(ca_file), **ports)


def resolve_local(host: str, family: int) -> str | None:
    return "127.0.0.1" if family == socket.AF_INET else None


def test_http_checks_pass_when_ews_405_and_eas_200(box: Settings, ca) -> None:  # noqa: ANN001
    authority, ca_file = ca
    with https_server(make_server_ctx(authority, None)) as port:
        d = deps_for(net_box(box, ca_file, https_port=port), resolve=resolve_local)
        ews = checks.check_http(d, "ews", "v4")
        eas = checks.check_http(d, "eas", "v4")
    assert ews.ok and "405" in ews.detail, ews
    assert eas.ok and "200" in eas.detail, eas
    assert ews.key == "http.ews.v4" and eas.key == "http.eas.v4"


def test_http_check_fails_on_wrong_status_with_the_status_in_the_detail(box: Settings, ca) -> None:  # noqa: ANN001
    authority, ca_file = ca
    with https_server(make_server_ctx(authority, None), ews=502, eas=503) as port:
        d = deps_for(net_box(box, ca_file, https_port=port), resolve=resolve_local)
        ews, eas = checks.check_http(d, "ews", "v4"), checks.check_http(d, "eas", "v4")
    assert not ews.ok and "502" in ews.detail and "405" in ews.detail
    assert not eas.ok and "503" in eas.detail


def test_http_check_fails_when_the_connection_is_refused(box: Settings, ca) -> None:  # noqa: ANN001
    _, ca_file = ca
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    closed_port = s.getsockname()[1]
    s.close()
    d = deps_for(net_box(box, ca_file, https_port=closed_port), resolve=resolve_local)
    res = checks.check_http(d, "ews", "v4")
    assert not res.ok and "refused" in res.detail


def test_http_check_rejects_an_untrusted_certificate(box: Settings, ca, tmp_path: Path) -> None:  # noqa: ANN001
    authority, _ = ca
    other_ca = trustme.CA()
    other = tmp_path / "other.pem"
    other_ca.cert_pem.write_to_path(str(other))
    with https_server(make_server_ctx(authority, None)) as port:
        d = deps_for(net_box(box, other, https_port=port), resolve=resolve_local)
        res = checks.check_http(d, "ews", "v4")
    assert not res.ok and "certificate rejected" in res.detail


def test_http_check_reports_a_missing_ipv6_record(box: Settings, ca) -> None:  # noqa: ANN001
    _, ca_file = ca
    d = deps_for(net_box(box, ca_file), resolve=resolve_local)
    res = checks.check_http(d, "ews", "v6")
    assert not res.ok and res.detail == "mail.test has no AAAA record"


@pytest.mark.skipif(not socket.has_ipv6, reason="no IPv6 on this host")
def test_http_check_over_ipv6(box: Settings, ca) -> None:  # noqa: ANN001
    authority, ca_file = ca
    try:
        with https_server(make_server_ctx(authority, None), family=socket.AF_INET6) as port:
            d = deps_for(
                net_box(box, ca_file, https_port=port),
                resolve=lambda h, f: "::1" if f == socket.AF_INET6 else None,
            )
            res = checks.check_http(d, "eas", "v6")
    except OSError:
        pytest.skip("cannot bind ::1")
    assert res.ok and res.key == "http.eas.v6"


def test_smtp_banner(box: Settings, ca) -> None:  # noqa: ANN001
    authority, ca_file = ca
    good = SmtpFake(make_server_ctx(authority, None))
    bad = SmtpFake(make_server_ctx(authority, None), mode="no-banner")
    good.start()
    bad.start()
    try:
        d = deps_for(net_box(box, ca_file, smtp_port=good.port), resolve=resolve_local)
        assert checks.check_smtp_banner(d, "v4").ok
        d2 = deps_for(net_box(box, ca_file, smtp_port=bad.port), resolve=resolve_local)
        res = checks.check_smtp_banner(d2, "v4")
        assert not res.ok and "no 220 banner" in res.detail
    finally:
        good.close()
        bad.close()


def test_smtp_cert_expiry_thresholds(box: Settings, ca) -> None:  # noqa: ANN001
    authority, ca_file = ca
    # The TLS handshake checks validity against the real clock, so these certificates (and the
    # check's own "now") are relative to it, not to the fixed NOW the other checks use.
    now_dt = datetime.now(UTC)
    far = SmtpFake(make_server_ctx(authority, now_dt + timedelta(days=60)))
    near = SmtpFake(make_server_ctx(authority, now_dt + timedelta(days=9)))
    expired = SmtpFake(make_server_ctx(authority, now_dt - timedelta(days=1)))
    for s in (far, near, expired):
        s.start()
    try:

        def run_for(srv: SmtpFake):  # noqa: ANN202
            d = deps_for(
                net_box(box, ca_file, smtp_port=srv.port),
                resolve=resolve_local,
                now=now_dt.timestamp,
            )
            return checks.check_cert_smtp(d, srv.port, "tls.smtp25", "TLS certificate on SMTP 25")

        ok = run_for(far)
        assert ok.ok and ("60.0 days left" in ok.detail or "59." in ok.detail), ok
        warn = run_for(near)
        assert not warn.ok and "days left" in warn.detail
        # The server loads a renewed pair by itself; a restart with a damaged one takes it down.
        assert "either none was renewed or the new one cannot be loaded" in warn.detail
        assert "check the certificate files before any restart" in warn.detail
        assert warn.confirm == 1
        dead = run_for(expired)
        assert not dead.ok  # an expired certificate fails verification outright
    finally:
        for s in (far, near, expired):
            s.close()


def test_smtp_cert_check_reports_no_starttls(box: Settings, ca) -> None:  # noqa: ANN001
    authority, ca_file = ca
    srv = SmtpFake(make_server_ctx(authority, None), mode="no-starttls")
    srv.start()
    try:
        d = deps_for(net_box(box, ca_file, smtp_port=srv.port), resolve=resolve_local)
        res = checks.check_cert_smtp(d, srv.port, "tls.smtp25", "x")
        assert not res.ok and "STARTTLS is not offered" in res.detail
    finally:
        srv.close()


def test_https_cert_expiry(box: Settings, ca) -> None:  # noqa: ANN001
    authority, ca_file = ca
    now_dt = datetime.now(UTC)  # real clock: see test_smtp_cert_expiry_thresholds
    soon = now_dt + timedelta(days=5)
    with https_server(make_server_ctx(authority, soon)) as port:
        res = checks.check_cert_https(
            deps_for(
                net_box(box, ca_file, https_port=port),
                resolve=resolve_local,
                now=now_dt.timestamp,
            )
        )
    assert not res.ok and ("5.0 days left" in res.detail or "4." in res.detail)


# --------------------------------------------------------------------------- #
# service / containers / disk
# --------------------------------------------------------------------------- #


def scripted(mapping: dict[str, Completed]) -> Callable[..., Completed]:
    """A `run` replacement: the first mapping key that is a substring of the command line wins."""

    def fake(cmd: list[str], **kw: object) -> Completed:
        line = " ".join(cmd)
        for needle, result in mapping.items():
            if needle in line:
                return result
        return Completed(127, "", f"unscripted: {line}")

    return fake


def test_service_check(box: Settings) -> None:
    up = deps_for(box, run=scripted({"is-active pyexchangeserver": Completed(0, "active\n", "")}))
    assert checks.check_service(up).ok
    down = deps_for(box, run=scripted({"is-active": Completed(3, "failed\n", "")}))
    res = checks.check_service(down)
    assert not res.ok and "failed" in res.detail


@pytest.mark.parametrize(
    ("out", "ok"),
    [
        ("true|healthy", True),
        ("true|", True),  # no healthcheck defined (redis)
        ("true|starting", True),
        ("true|unhealthy", False),
        ("false|", False),
    ],
)
def test_container_check(box: Settings, out: str, ok: bool) -> None:
    d = deps_for(box, run=scripted({"docker inspect": Completed(0, out + "\n", "")}))
    assert checks.check_container(d, "rspamd").ok is ok


def test_container_check_missing(box: Settings) -> None:
    d = deps_for(box, run=scripted({"docker inspect": Completed(1, "", "No such object")}))
    res = checks.check_container(d, "rspamd")
    assert not res.ok and res.key == "container.rspamd"


def test_disk_check(box: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    def statvfs(pct_used: float):  # noqa: ANN202
        total = 1000
        used = int(total * pct_used / 100)
        return os.statvfs_result((4096, 4096, total, total - used, total - used, 0, 0, 0, 0, 255))

    monkeypatch.setattr(checks.os, "statvfs", lambda p: statvfs(98))
    bad = checks.check_disk(deps_for(box))
    assert not bad.ok and "98% used" in bad.detail and "limit 85%" in bad.detail
    monkeypatch.setattr(checks.os, "statvfs", lambda p: statvfs(60))
    assert checks.check_disk(deps_for(box)).ok
    monkeypatch.setattr(checks.os, "statvfs", lambda p: statvfs(85))
    assert not checks.check_disk(deps_for(box)).ok  # the limit itself trips it


# --------------------------------------------------------------------------- #
# the outbound queue (real schema, read-only)
# --------------------------------------------------------------------------- #


def make_live_db(box: Settings, rows: list[dict[str, Any]]) -> Path:
    from pyexchangeserver.store import (
        create_db_engine,
        create_session_factory,
        init_schema,
        session_scope,
    )
    from pyexchangeserver.store.models import OutboundMessage

    db = Path(str(box.app_env_file.read_text(encoding="utf-8")).split("sqlite:///")[1].split()[0])
    engine = create_db_engine(f"sqlite:///{db}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as s:
        for i, r in enumerate(rows):
            s.add(
                OutboundMessage(
                    envelope_from="a@x.test",
                    envelope_to='["b@y.test"]',
                    mime_blob=b"Subject: x\r\n\r\nbody",
                    state=r.get("state", "queued"),
                    attempts=r.get("attempts", 0),
                    created_at=NOW_DT - timedelta(minutes=float(r.get("age_min", 1))),  # type: ignore[arg-type]
                    client_id=f"c{i}",
                )
            )
    engine.dispose()
    return db


NOW_DT = datetime.fromtimestamp(NOW, UTC)


def test_queue_check_healthy_and_empty(box: Settings) -> None:
    make_live_db(box, [])
    res = checks.check_queue(deps_for(box))
    assert res.ok and res.detail == "0 queued, 0 failed in 24 h"


def test_queue_check_flags_mail_the_relay_never_picked_up(box: Settings) -> None:
    make_live_db(box, [{"state": "queued", "attempts": 0, "age_min": 25}])
    res = checks.check_queue(deps_for(box))
    assert not res.ok and "the relay is not picking it up" in res.detail


def test_queue_check_flags_a_rule_send_nobody_has_composed(box: Settings) -> None:
    """A rule's forward the delivery recorded and nobody composed (state ``composing``)
    is mail like a queued one: the relay's pass composes it within seconds, so
    one that waits is flagged the same way."""
    make_live_db(box, [{"state": "composing", "attempts": 0, "age_min": 25}])
    res = checks.check_queue(deps_for(box))
    assert not res.ok and "the relay is not picking it up" in res.detail


def test_queue_check_tolerates_a_rule_send_that_was_just_recorded(box: Settings) -> None:
    make_live_db(box, [{"state": "composing", "attempts": 0, "age_min": 1}])
    res = checks.check_queue(deps_for(box))
    assert res.ok and res.detail.startswith("1 queued")


def test_queue_check_tolerates_recent_and_deferred_mail(box: Settings) -> None:
    make_live_db(
        box,
        [
            {"state": "queued", "attempts": 0, "age_min": 2},  # just queued
            {"state": "queued", "attempts": 3, "age_min": 90},  # greylisted, retrying
            {"state": "sent", "attempts": 1, "age_min": 9000},
        ],
    )
    res = checks.check_queue(deps_for(box))
    assert res.ok and res.detail.startswith("2 queued")


def test_queue_check_flags_long_deferrals_and_bulk_failures(box: Settings) -> None:
    make_live_db(
        box,
        [{"state": "queued", "attempts": 6, "age_min": 300}]
        + [{"state": "failed", "attempts": 9, "age_min": 60 * i} for i in range(1, 7)]
        + [{"state": "failed", "attempts": 9, "age_min": 60 * 48}],  # older than 24 h: not counted
    )
    res = checks.check_queue(deps_for(box))
    assert not res.ok
    assert "1 queued, oldest 300 min" in res.detail
    assert "6 sends failed in 24 h" in res.detail


def test_queue_check_is_read_only_and_survives_a_missing_database(box: Settings) -> None:
    db = make_live_db(box, [{"state": "queued", "attempts": 0, "age_min": 25}])
    before = db.stat().st_mtime_ns, db.read_bytes()
    checks.check_queue(deps_for(box))
    assert (db.stat().st_mtime_ns, db.read_bytes()) == before
    db.unlink()
    for sidecar in (Path(f"{db}-wal"), Path(f"{db}-shm")):
        sidecar.unlink(missing_ok=True)
    res = checks.check_queue(deps_for(box))
    assert not res.ok and "cannot find the database" in res.detail


# --------------------------------------------------------------------------- #
# Litestream
# --------------------------------------------------------------------------- #

LIST_OK = json.dumps(
    {
        "databases": [
            {"path": "/DB", "status": "replicating", "last_sync_at": "2026-10-16T11:59:30.5Z"}
        ]
    }
)


def ls_runner(
    box: Settings,
    *,
    listing: str = LIST_OK,
    local: str = "0000000000000010",
    remote: str = "0000000000000010",
    snapshot_ts: str = "2026-10-16T03:00:00Z",
    rc: int = 0,
) -> Callable[..., Completed]:
    db = str(checks.app_db_path(box))
    status = json.dumps([{"database": db, "status": "ok", "local_txid": local, "wal_size": "1 kB"}])
    l0 = json.dumps(
        [{"level": 0, "min_txid": remote, "max_txid": remote, "size": 9, "timestamp": "x"}]
    )
    l9 = json.dumps(
        [{"level": 9, "min_txid": "1", "max_txid": "1", "size": 9, "timestamp": snapshot_ts}]
    )
    return scripted(
        {
            " list ": Completed(rc, listing.replace("/DB", db), ""),
            " status ": Completed(rc, "level=INFO noise\n" + status, ""),
            "-level 0": Completed(rc, l0, ""),
            "-level 9": Completed(rc, l9, ""),
        }
    )


def test_litestream_sync_healthy(box: Settings) -> None:
    make_live_db(box, [])
    res = checks.check_litestream_sync(deps_for(box, run=ls_runner(box)))
    assert res.ok and "synced 30 s ago" in res.detail


def test_litestream_sync_behind(box: Settings) -> None:
    make_live_db(box, [])
    waits: list[float] = []
    deps = deps_for(box, run=ls_runner(box, local="0000000000000020"), sleep=waits.append)
    res = checks.check_litestream_sync(deps)
    assert not res.ok and "replica is behind" in res.detail
    assert waits == [checks.LITESTREAM_CATCH_UP_S]  # it looked again before saying so


def test_litestream_sync_in_flight_is_not_lag(box: Settings) -> None:
    """The replica one transaction short at the first look and caught up at the second is a sync
    in flight (Litestream uploads about once a second), not lag: no alert."""
    make_live_db(box, [])
    behind = ls_runner(box, local="0000000000000011")
    caught_up = ls_runner(box, local="0000000000000011", remote="0000000000000011")
    looks: list[str] = []

    def run(cmd: list[str], **kw: object) -> Completed:
        if "-level" in cmd and "0" in cmd:
            looks.append("ltx")
            return (behind if len(looks) == 1 else caught_up)(cmd, **kw)
        return behind(cmd, **kw)

    res = checks.check_litestream_sync(deps_for(box, run=run, sleep=lambda _s: None))
    assert res.ok and "txid 17" in res.detail
    assert looks == ["ltx", "ltx"]


def test_litestream_sync_stale_status_and_dead_socket(box: Settings) -> None:
    make_live_db(box, [])
    stale = LIST_OK.replace("11:59:30.5Z", "11:50:00Z")
    res = checks.check_litestream_sync(deps_for(box, run=ls_runner(box, listing=stale)))
    assert not res.ok and "last sync" in res.detail
    paused = LIST_OK.replace("replicating", "stopped")
    assert (
        "not 'replicating'"
        in checks.check_litestream_sync(deps_for(box, run=ls_runner(box, listing=paused))).detail
    )
    dead = checks.check_litestream_sync(deps_for(box, run=ls_runner(box, rc=1)))
    assert not dead.ok and "control socket" in dead.detail


def test_litestream_sync_unreadable_replica(box: Settings) -> None:
    make_live_db(box, [])
    base = ls_runner(box)

    def broken_ltx(cmd: list[str], **kw: object) -> Completed:
        if "ltx" in cmd:
            return Completed(1, "", "access denied")
        return base(cmd, **kw)

    res = checks.check_litestream_sync(deps_for(box, run=broken_ltx))
    assert not res.ok and "cannot list the replica" in res.detail


def test_litestream_snapshot_age(box: Settings) -> None:
    make_live_db(box, [])
    assert checks.check_litestream_snapshot(deps_for(box, run=ls_runner(box))).ok
    old = checks.check_litestream_snapshot(
        deps_for(box, run=ls_runner(box, snapshot_ts="2026-10-14T03:00:00Z"))
    )
    assert not old.ok and "57 h old" in old.detail


def test_json_extraction_skips_log_noise() -> None:
    assert checks._json_from('time=1 level=INFO msg="x"\n[ {"a": 1} ]\n') == [{"a": 1}]
    assert checks._json_from("no json here") is None


def test_litestream_service_check(box: Settings) -> None:
    assert checks.check_litestream_service(
        deps_for(box, run=scripted({"is-active litestream": Completed(0, "active\n", "")}))
    ).ok
    res = checks.check_litestream_service(
        deps_for(box, run=scripted({"is-active": Completed(3, "inactive\n", "")}))
    )
    assert not res.ok and "inactive" in res.detail


# --------------------------------------------------------------------------- #
# timer-job freshness
# --------------------------------------------------------------------------- #


def job(box: Settings, **kw: object) -> checks.Result:
    return checks.check_job(
        deps_for(box, **kw),
        "last_config_backup",
        "backup.config",
        "Nightly config backup",
        36 * 3600,
        2 * 3600,
    )


def stamp(hours_ago: float) -> str:
    return (NOW_DT - timedelta(hours=hours_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def test_job_fresh_stale_and_failed(box: Settings) -> None:
    f = box.state_dir / "last_config_backup.json"
    atomic_write_json(f, {"ok": True, "last_success": stamp(5)})
    assert job(box).ok
    atomic_write_json(f, {"ok": True, "last_success": stamp(40)})
    res = job(box)
    assert not res.ok and "40 h ago" in res.detail
    atomic_write_json(f, {"ok": False, "last_success": stamp(30)})
    assert job(box).ok  # one failed run is the job's own alert; the monitor only watches staleness
    atomic_write_json(f, {"ok": False, "last_success": stamp(50)})
    assert "the last run failed" in job(box).detail


def test_job_never_run(box: Settings) -> None:
    res = job(box)
    assert not res.ok and "never succeeded" in res.detail
    # within the install grace period after the monitor first ran
    graced = job(box, first_seen=NOW - 3600)
    assert graced.ok and "install grace" in graced.detail
    assert not job(box, first_seen=NOW - 5 * 3600).ok


# --------------------------------------------------------------------------- #
# the registry
# --------------------------------------------------------------------------- #


def test_all_checks_cover_every_required_area(box: Settings) -> None:
    keys = [k for k, _ in checks.all_checks(deps_for(box))]
    for want in (
        "service.pyexchange",
        "http.ews.v4",
        "http.ews.v6",
        "http.eas.v4",
        "http.eas.v6",
        "smtp.banner.v4",
        "smtp.banner.v6",
        "tls.https",
        "tls.smtp25",
        "tls.smtp587",
        "queue.outbound",
        "disk.root",
        "litestream.service",
        "litestream.sync",
        "litestream.snapshot",
        "backup.config",
        "backup.drill",
        "container.rspamd",
        "container.rspamd-redis",
    ):
        assert want in keys, want
    assert len(keys) == len(set(keys))


def test_a_crashing_check_becomes_a_failing_result_not_a_dead_monitor(
    box: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(deps: Deps) -> checks.Result:
        raise RuntimeError("secret detail that must not be echoed")

    monkeypatch.setattr(checks, "check_service", boom)
    logged: list[str] = []
    results = checks.run_all(
        deps_for(box, run=scripted({}), resolve=lambda h, f: None),
        log=logged.append,
        skip=lambda k: k != "service.pyexchange",
    )
    assert len(results) == 1 and not results[0].ok
    assert "crashed (RuntimeError)" in results[0].detail
    assert "secret detail" not in results[0].detail + "".join(logged)


def test_checks_run_concurrently_so_a_dead_network_costs_one_timeout(
    box: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time as _time

    def slow(key: str):  # noqa: ANN202
        def fn() -> checks.Result:
            _time.sleep(0.4)
            return checks.Result(key, True, "", key)

        return fn

    monkeypatch.setattr(
        checks, "all_checks", lambda deps: [(f"k{i}", slow(f"k{i}")) for i in range(8)]
    )
    started = _time.monotonic()
    results = checks.run_all(deps_for(box))
    elapsed = _time.monotonic() - started
    assert [r.key for r in results] == [f"k{i}" for i in range(8)]  # registry order is kept
    assert elapsed < 2.0  # serial would be 3.2 s


def test_thresholds_defaults_match_the_brief() -> None:
    t = Thresholds()
    assert t.disk_percent == 85 and t.cert_days == 14
