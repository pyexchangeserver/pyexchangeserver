"""The monitor in Docker mode (``PYX_OPS_DEPLOYMENT=docker``): the settings, the check list, and the
checks that go over the compose network instead of asking systemd or Docker."""

from __future__ import annotations

import socket
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import pytest

from pyxops import checks, drill
from pyxops.checks import Deps, Thresholds
from pyxops.common import Completed, Secrets, Settings, app_db_path, load_secrets

HOST_ENV = {
    "PYX_OPS_DEPLOYMENT": "docker",
    "PYEXCHANGE_HELO_NAME": "mail.example.org",
    "PYEXCHANGE_DIRECT_WEB_HOST": "webmail.example.org",
}
S3 = Secrets(access_key_id="AKIAEXAMPLE000", secret_access_key="s3cret-example", bucket="b",
             endpoint="https://s3.example.org")  # fmt: skip


def docker_settings(**kw: object) -> Settings:
    return replace(Settings.from_env(HOST_ENV), **kw)  # type: ignore[arg-type]


# --------------------------------------------------------------------------- #
# settings
# --------------------------------------------------------------------------- #


def test_the_default_deployment_is_systemd_and_unchanged() -> None:
    s = Settings.from_env({})
    assert not s.docker and s.deployment == "systemd"
    assert s.state_dir == Path("/var/lib/pyx-monitor") and s.disk_path == "/"
    assert s.s3_env_file.name == "s3.env" and s.ntfy_env_file.name == "ntfy.env"
    assert s.logs_hint == "journalctl -u pyexchangeserver"


def test_docker_defaults() -> None:
    s = Settings.from_env(HOST_ENV)
    assert s.docker
    assert (s.app_dir, s.data_dir) == (Path("/app"), Path("/data"))
    assert s.database == Path("/data/pyexchange.db")
    assert s.state_dir == Path("/data/monitor")
    assert s.drill_tmp == Path("/data/.drill-tmp")
    assert s.litestream_bin == "/usr/local/bin/litestream"
    assert s.litestream_config == Path("/etc/litestream.yml")
    assert s.litestream_socket == Path("/data/.litestream.sock")
    assert s.disk_path == "/data"
    assert s.public_host == "mail.example.org" and s.webmail_host == "webmail.example.org"
    assert s.server_host == "pyexchange" and s.server_smtp_port == 2525
    assert s.rspamd_url == ""
    assert s.logs_hint == "docker compose logs pyexchange"


def test_docker_secrets_are_the_mounted_files() -> None:
    s = Settings.from_env(HOST_ENV)
    assert s.s3_env_file == Path("/run/secrets/litestream.env")
    assert s.ntfy_env_file == Path("/run/secrets/monitor.env")
    assert s.ssec_key_file == Path("/run/secrets/ssec.key")


def test_docker_names_come_from_the_servers_own_environment() -> None:
    s = Settings.from_env(
        {
            **HOST_ENV,
            "PYEXCHANGE_SMTP_PORT": "2626",
            "PYEXCHANGE_RSPAMD_URL": "http://rspamd:11333/",
        }
    )
    assert s.server_smtp_port == 2626 and s.rspamd_url == "http://rspamd:11333"
    assert Settings.from_env({**HOST_ENV, "PYEXCHANGE_SMTP_PORT": "x"}).server_smtp_port == 2525


def test_ops_variables_still_override_the_docker_defaults() -> None:
    s = Settings.from_env(
        {
            **HOST_ENV,
            "PYX_OPS_STATE_DIR": "/elsewhere",
            "PYX_OPS_PUBLIC_HOST": "other.example.org",
            "PYX_OPS_DISK_PATH": "/",
            "PYX_OPS_SERVER_HOST": "srv",
            "PYX_OPS_SERVER_SMTP_PORT": "99",
        }
    )
    assert s.state_dir == Path("/elsewhere") and s.public_host == "other.example.org"
    assert s.disk_path == "/" and s.server_host == "srv" and s.server_smtp_port == 99
    assert s.app_dir == Path("/app")  # the rest stays


def test_docker_secrets_load_from_the_two_files(tmp_path: Path) -> None:
    (tmp_path / "monitor.env").write_text(
        "PYX_NTFY_URL=https://ntfy.invalid/topic-example-1\nPYX_HEALTHCHECK_URL=https://hc.invalid/x1\n"
    )
    (tmp_path / "litestream.env").write_text(
        "LITESTREAM_ACCESS_KEY_ID=AKIAEXAMPLE000\nLITESTREAM_SECRET_ACCESS_KEY=s3cret-example\n"
        "PYX_BACKUP_BUCKET=b\nPYX_BACKUP_ENDPOINT=https://s3.example.org\nPYX_BACKUP_REGION=eu-1\n"
    )
    (tmp_path / "ssec.key").write_text("a2V5\n")
    sec = load_secrets(docker_settings(backup_dir=tmp_path))
    assert sec.ntfy_url.endswith("topic-example-1") and sec.healthcheck_url
    assert sec.backup_configured and sec.region == "eu-1" and sec.ssec_key_b64 == "a2V5"
    assert sec.litestream_env({})["PYX_BACKUP_REGION"] == "eu-1"
    assert "PYX_BACKUP_REGION" not in Secrets(bucket="b").litestream_env({})


def test_backup_configured_needs_every_s3_setting() -> None:
    assert S3.backup_configured
    assert not Secrets().backup_configured
    assert not replace(S3, endpoint="").backup_configured
    assert not replace(S3, access_key_id="").backup_configured


def test_docker_reads_the_servers_settings_from_the_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("PYEXCHANGE_DATABASE_URL", f"sqlite+pysqlite:///{tmp_path}/x.db")
    assert app_db_path(docker_settings()) == tmp_path / "x.db"
    monkeypatch.setenv("PYEXCHANGE_STATE_DIR", str(tmp_path / "state"))
    assert checks.renewal_status_path(docker_settings()) == tmp_path / "state/tls/renewal.json"


# --------------------------------------------------------------------------- #
# the list of checks
# --------------------------------------------------------------------------- #


def keys(settings: Settings, secrets: Secrets | None = None) -> list[str]:
    deps = Deps(settings=settings, secrets=secrets or Secrets())
    return [k for k, _fn in checks.all_checks(deps)]


def test_docker_list_without_backup_or_rspamd() -> None:
    # IPv4 only: a rootless host cannot pass IPv6 to the container, so no AAAA is not an alert
    assert keys(docker_settings()) == [
        "service.pyexchange",
        "http.ews.v4",
        "http.eas.v4",
        "smtp.banner.v4",
        "tls.https",
        "tls.smtp25",
        "tls.smtp587",
        "queue.outbound",
        "blobs.garbage",
        "disk.root",
        "web.totp_lock",
        "http.webmail.v4",
    ]


def test_docker_checks_ipv6_too_when_it_is_turned_on() -> None:
    both = keys(docker_settings(ip_families="v4 v6"))
    for key in ("http.ews.v6", "http.eas.v6", "smtp.banner.v6", "http.webmail.v6"):
        assert key in both
    assert (
        Settings.from_env(
            {"PYX_OPS_IP_FAMILIES": "v4 v6", "PYX_OPS_DEPLOYMENT": "docker"}
        ).ip_families
        == "v4 v6"
    )


def test_the_families_setting_ignores_nonsense_and_never_drops_ipv4() -> None:
    assert checks.ip_families(docker_settings(ip_families="v9 nothing")) == ("v4",)
    assert checks.ip_families(Settings()) == ("v4", "v6")


def test_docker_list_with_backup_has_the_litestream_checks_but_not_the_service_or_bundle() -> None:
    got = keys(docker_settings(), S3)
    assert {"litestream.sync", "litestream.snapshot", "backup.drill"} <= set(got)
    assert "litestream.service" not in got and "backup.config" not in got


def test_docker_list_with_rspamd_checks_it_over_the_network() -> None:
    got = keys(docker_settings(rspamd_url="http://rspamd:11333"))
    assert "container.rspamd" in got and "container.rspamd-redis" in got


def test_docker_list_never_asks_docker() -> None:
    got = keys(docker_settings(rspamd_url="http://rspamd:11333", front_door_container="bunker"), S3)
    assert "container.bunker" not in got

    def boom(*_a: object, **_k: object) -> Completed:
        raise AssertionError("a docker-mode check ran a command")

    deps = Deps(settings=docker_settings(rspamd_url="http://127.0.0.1:1"), run=boom)
    deps.thresholds = Thresholds(net_timeout_s=1)
    for key, fn in checks.all_checks(deps):
        if key.startswith("container."):
            assert not fn().ok  # refused connection, not a command


def test_systemd_list_is_as_before(box: Settings) -> None:
    got = keys(box)
    for k in (
        "litestream.service",
        "litestream.sync",
        "backup.config",
        "backup.drill",
        "container.rspamd",
        "container.rspamd-redis",
    ):
        assert k in got


# --------------------------------------------------------------------------- #
# the checks over the network
# --------------------------------------------------------------------------- #


class Fake(threading.Thread):
    """A one-reply TCP server: sends ``greeting`` on connect, or answers ``reply`` after reading."""

    def __init__(self, *, greeting: bytes = b"", reply: bytes = b"") -> None:
        super().__init__(daemon=True)
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(4)
        self.port = self.sock.getsockname()[1]
        self.greeting, self.reply = greeting, reply
        self.start()

    def run(self) -> None:
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            with conn:
                conn.settimeout(2)
                try:
                    if self.greeting:
                        conn.sendall(self.greeting)
                    data = conn.recv(4096)
                    if self.reply:
                        if data.startswith(b"GET"):
                            body = self.reply
                            conn.sendall(
                                b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(body) + body
                            )
                        else:
                            conn.sendall(self.reply)
                except OSError:
                    pass


def closed_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@contextmanager
def fake(**kw: bytes) -> Iterator[Fake]:
    server = Fake(**kw)
    try:
        yield server
    finally:
        server.sock.close()


def net_deps(**kw: object) -> Deps:
    deps = Deps(settings=docker_settings(server_host="127.0.0.1", **kw))
    deps.thresholds = Thresholds(net_timeout_s=3)
    return deps


def test_service_check_wants_a_220_greeting() -> None:
    with fake(greeting=b"220 mail.example.org ESMTP\r\n") as srv:
        res = checks.check_service(net_deps(server_smtp_port=srv.port))
    assert res.ok and res.key == "service.pyexchange" and "220" in res.detail


def test_service_check_fails_on_another_greeting_and_on_a_closed_port() -> None:
    with fake(greeting=b"554 no service\r\n") as srv:
        res = checks.check_service(net_deps(server_smtp_port=srv.port))
    assert not res.ok and "no 220" in res.detail
    port = closed_port()
    res = checks.check_service(net_deps(server_smtp_port=port))
    assert not res.ok and "refused" in res.detail


def test_service_check_in_docker_mode_does_not_ask_systemctl() -> None:
    def boom(*_a: object, **_k: object) -> Completed:
        raise AssertionError("systemctl asked")

    deps = net_deps(server_smtp_port=1)
    deps.run = boom
    assert not checks.check_service(deps).ok


def test_rspamd_answers_pong() -> None:
    with fake(reply=b"pong\r\n") as srv:
        res = checks._rspamd_ping(net_deps(rspamd_url=f"http://127.0.0.1:{srv.port}"))
    assert res.ok and res.key == "container.rspamd"


def test_rspamd_wrong_answer_or_no_answer_fails() -> None:
    with fake(reply=b"<html>nope</html>") as srv:
        res = checks._rspamd_ping(net_deps(rspamd_url=f"http://127.0.0.1:{srv.port}"))
    assert not res.ok and "expected pong" in res.detail
    port = closed_port()
    assert not checks._rspamd_ping(net_deps(rspamd_url=f"http://127.0.0.1:{port}")).ok
    assert not checks._rspamd_ping(net_deps(rspamd_url="rspamd:11333")).ok


def test_redis_answers_pong() -> None:
    with fake(reply=b"+PONG\r\n") as srv:
        res = checks._redis_ping(net_deps(redis_container="127.0.0.1", redis_port=srv.port))
    assert res.ok and res.key == "container.rspamd-redis"


def test_redis_wrong_answer_or_closed_port_fails() -> None:
    with fake(reply=b"-NOAUTH Authentication required.\r\n") as srv:
        res = checks._redis_ping(net_deps(redis_container="127.0.0.1", redis_port=srv.port))
    assert not res.ok and "+PONG" in res.detail
    port = closed_port()
    res = checks._redis_ping(net_deps(redis_container="127.0.0.1", redis_port=port))
    assert not res.ok


def test_hints_name_the_docker_commands() -> None:
    assert "docker compose logs pyexchange" in docker_settings().logs_hint
    msg = checks._connect(Deps(settings=docker_settings(public_host="")), "v4", 1)
    assert isinstance(msg, str) and "PYEXCHANGE_HELO_NAME" in msg


def test_blob_garbage_hint_names_the_log_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sqlite3

    db = tmp_path / "d.db"
    con = sqlite3.connect(db)
    con.executescript(
        "CREATE TABLE blob (id INTEGER PRIMARY KEY, refs INTEGER, size INTEGER, "
        "garbage_since REAL);"
        "CREATE TABLE item (mime_body_id INTEGER); CREATE TABLE attachment (blob_id INTEGER);"
        "CREATE TABLE outbound_message (body_id INTEGER);"
        "INSERT INTO blob VALUES (1, 0, 10, 1.0);"
    )
    con.commit()
    con.close()
    monkeypatch.setenv("PYEXCHANGE_DATABASE_URL", f"sqlite:///{db}")
    for settings, hint in (
        (docker_settings(), "docker compose logs pyexchange"),
        (
            replace(Settings(), database_file=db, app_env_file=tmp_path / "none.env"),
            "journalctl -u pyexchangeserver",
        ),
    ):
        res = checks.check_blob_garbage(Deps(settings=settings, now=lambda: 1e9))
        assert not res.ok and hint in res.detail


# --------------------------------------------------------------------------- #
# the restore drill without S3
# --------------------------------------------------------------------------- #


def test_docker_drill_makes_no_s3_client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def no_bucket(_secrets: Secrets) -> object:
        raise AssertionError("a Docker drill built an S3 client")

    seen: dict[str, object] = {}

    def fake_run_drill(settings: Settings, secrets: Secrets, bucket: object) -> drill.DrillReport:
        seen["bucket"] = bucket
        report = drill.DrillReport()
        report.add("restore latest", True, "ok")
        return report

    monkeypatch.setattr(drill, "make_bucket", no_bucket)
    monkeypatch.setattr(drill, "run_drill", fake_run_drill)
    monkeypatch.setattr(
        drill, "Settings", type("S", (), {"from_env": staticmethod(docker_settings)})
    )
    monkeypatch.setattr(drill, "record_job", lambda *a, **k: None)
    assert drill.main([]) == 0
    assert seen["bucket"] is None


def test_run_drill_without_a_bucket_skips_the_bundle_steps(tmp_path: Path) -> None:
    report = drill.run_drill(
        docker_settings(database_file=tmp_path / "missing.db", drill_tmp=tmp_path),
        S3,
        None,
    )
    assert [st.name for st in report.steps] == ["live database"] and not report.ok
