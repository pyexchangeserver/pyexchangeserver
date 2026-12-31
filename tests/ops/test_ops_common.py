"""Settings, env files, secret redaction, ntfy / health-check delivery, state files."""

from __future__ import annotations

import http.server
import threading
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from alert_service import alert_service
from pyexchangeserver.adminops import pushhook
from pyexchangeserver.adminops.notices import Notice
from pyexchangeserver.config import Config
from pyxops import common
from pyxops.common import Redactor, Secrets, Settings, load_secrets, read_env_file


def test_settings_defaults_are_the_production_layout() -> None:
    s = Settings()
    assert s.backup_dir == Path("/etc/pyexchangeserver/backup")
    assert s.ssec_key_file == Path("/etc/pyexchangeserver/backup/ssec.key")
    assert s.config_prefix == "pyexchange/config/"
    assert s.litestream_bin == "/usr/local/bin/litestream"
    assert s.public_host == ""  # no host of any one installation
    assert (s.https_port, s.smtp_port, s.submission_port) == (443, 25, 587)


def test_settings_env_overrides(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    s = Settings.from_env(
        {
            "PYX_OPS_STATE_DIR": str(tmp_path),
            "PYX_OPS_S3_PREFIX": "_ops1-test/abc",
            "PYX_OPS_HTTPS_PORT": "8443",
            "PYX_OPS_PUBLIC_HOST": "mail.example.test",
            "PYX_OPS_UNKNOWN": "ignored",
        }
    )
    assert s.state_dir == tmp_path
    assert s.config_prefix == "_ops1-test/abc/config/"
    assert s.https_port == 8443 and isinstance(s.https_port, int)
    assert s.public_host == "mail.example.test"


def test_env_file_parsing(tmp_path: Path) -> None:
    f = tmp_path / "x.env"
    f.write_text(
        "# comment\n\nA=1\nexport B=two\nC=\"quoted value\"\nD='single'\n"
        "E=a=b=c\n  F = spaced \nnoequals\n",
        encoding="utf-8",
    )
    assert read_env_file(f) == {
        "A": "1",
        "B": "two",
        "C": "quoted value",
        "D": "single",
        "E": "a=b=c",
        "F": "spaced",
    }
    assert read_env_file(tmp_path / "missing.env") == {}


def test_secrets_load_and_never_appear_in_repr(box: Settings) -> None:
    sec = load_secrets(box)
    assert sec.bucket == "testbucket" and sec.endpoint == "https://s3.invalid"
    text = repr(sec)
    for secret in sec.values():
        assert secret not in text
    # the ntfy topic is registered on its own too, not only the whole URL
    assert "very-secret-topic-xyz" in sec.values()
    assert "hc-secret-uuid-999" in sec.values()


def test_redactor_scrubs_urls_and_parts() -> None:
    sec = Secrets(
        ntfy_url="https://ntfy.sh/topic-secret-12345",
        access_key_id="AKIAEXAMPLE000",
        secret_access_key="s3cr3t-value-xyz",
    )
    red = Redactor(sec.values())
    line = (
        "POST https://ntfy.sh/topic-secret-12345 failed; "
        "key AKIAEXAMPLE000 / s3cr3t-value-xyz; topic-secret-12345"
    )
    out = red(line)
    assert "topic-secret" not in out and "AKIAEXAMPLE000" not in out and "s3cr3t" not in out
    assert out.count("***") >= 3


def test_short_values_are_not_treated_as_secrets() -> None:
    assert Secrets(access_key_id="abc").values() == []


@contextmanager
def http_server(status: int = 200) -> Iterator[tuple[str, list[dict[str, Any]]]]:
    seen: list[dict[str, Any]] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def _do(self) -> None:
            n = int(self.headers.get("Content-Length") or 0)
            seen.append(
                {
                    "method": self.command,
                    "path": self.path,
                    "headers": dict(self.headers),
                    "body": self.rfile.read(n) if n else b"",
                }
            )
            self.send_response(status)
            self.end_headers()

        def do_POST(self) -> None:  # noqa: N802 - http.server dispatch names
            self._do()

        def do_GET(self) -> None:  # noqa: N802
            self._do()

        def log_message(self, format: str, *args: Any) -> None:
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}", seen
    finally:
        srv.shutdown()
        srv.server_close()


def test_send_ntfy_posts_title_priority_tags_and_body() -> None:
    with http_server() as (base, seen):
        assert common.send_ntfy(
            f"{base}/topic", "[pyx] ALERT: disk", "98% used", priority="high", tags="warning"
        )
    req = seen[0]
    assert req["method"] == "POST" and req["path"] == "/topic"
    assert req["body"] == b"98% used"
    h = req["headers"]
    assert h["Title"] == "[pyx] ALERT: disk" and h["Priority"] == "high" and h["Tags"] == "warning"


def test_send_ntfy_title_is_ascii_and_failure_does_not_raise_or_leak(
    capsys: pytest.CaptureFixture[str],
) -> None:
    red = Redactor(["supersecrettopic"])
    # port 9 (discard) refused on loopback: delivery fails
    ok = common.send_ntfy(
        "http://127.0.0.1:9/supersecrettopic", "café ☃", "body", redact=red, timeout=2
    )
    assert ok is False
    assert "supersecrettopic" not in capsys.readouterr().out
    with http_server() as (base, seen):
        common.send_ntfy(f"{base}/t", "café ☃ title", "x")
        assert seen[0]["headers"]["Title"].isascii()


def test_send_ntfy_http_error_is_false() -> None:
    with http_server(status=500) as (base, _seen):
        assert common.send_ntfy(f"{base}/t", "t", "m", timeout=3) is False


def test_send_ntfy_without_url_does_nothing() -> None:
    assert common.send_ntfy("", "t", "m") is False


@pytest.mark.parametrize("through_a_proxy", [False, True])
def test_the_servers_own_alerts_have_the_form_of_the_monitors(
    through_a_proxy: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In a container both go to the address in secrets/monitor.env, the server's from
    ``adminops/pushhook.py``. What works for the one works for the other: an access token in the
    address, and a proxy that the environment names."""
    notice = Notice(kind="admin-granted", subject="s", body="b")
    sentence, priority = pushhook.sentence_for(notice)
    with alert_service() as service:
        address = service.url + "?auth=QmVhcmVyIHRr"
        if through_a_proxy:
            monkeypatch.setenv("http_proxy", service.url)
            monkeypatch.setattr(urllib.request, "_opener", None)  # (made once, with its proxies)
            address = "http://ntfy.invalid/topic?auth=QmVhcmVyIHRr"
        assert common.send_ntfy(address, pushhook.TITLE, sentence, priority=priority)
        config = Config(deployment="docker", ntfy_url=address)
        hook = pushhook.hook_for(config, run=lambda work: work())
        assert hook is not None
        hook(notice)
    monitors, servers = service.posts
    assert servers == monitors
    assert servers.method == "POST" and servers.path.endswith("?auth=QmVhcmVyIHRr")
    assert servers.path.startswith("http://ntfy.invalid/") is through_a_proxy


def test_ping_healthcheck() -> None:
    with http_server() as (base, seen):
        assert common.ping_healthcheck(f"{base}/ping/uuid") is True
    assert seen[0]["method"] == "GET" and seen[0]["path"] == "/ping/uuid"
    assert common.ping_healthcheck("") is False


def test_atomic_write_json_is_private_and_replaces(tmp_path: Path) -> None:
    p = tmp_path / "d" / "s.json"
    common.atomic_write_json(p, {"a": 1})
    common.atomic_write_json(p, {"a": 2})
    assert common.read_json(p) == {"a": 2}
    assert p.stat().st_mode & 0o777 == 0o600
    assert [x.name for x in p.parent.iterdir()] == ["s.json"]  # no temp files left


def test_record_job_keeps_the_last_success_across_a_failure(box: Settings) -> None:
    common.record_job(box, "job", ok=True, detail="fine", now=1_000_000)
    common.record_job(box, "job", ok=False, detail="broke", now=2_000_000)
    rec = common.read_json(box.state_dir / "job.json")
    assert rec["ok"] is False and rec["detail"] == "broke"
    assert rec["last_success"] == common.iso(1_000_000)
    assert rec["last_attempt"] == common.iso(2_000_000)


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (
            "sqlite:////var/lib/pyexchange/pyexchange.db",
            Path("/var/lib/pyexchange/pyexchange.db"),
        ),
        ("sqlite+pysqlite:////abs/x.db", Path("/abs/x.db")),
        ("sqlite:///rel/x.db", Path("/app/rel/x.db")),
        ("sqlite://", None),
        ("sqlite:///:memory:", None),
        ("postgresql://u@h/db", None),
        ("", None),
    ],
)
def test_db_path_from_url(url: str, expected: Path | None) -> None:
    assert common.db_path_from_url(url, Path("/app")) == expected


def test_run_never_raises() -> None:
    assert common.run(["/nonexistent/binary"]).returncode == 127
    assert common.run(["sleep", "5"], timeout=0.2).returncode == 124
    done = common.run(["echo", "hi"])
    assert done.ok and done.stdout.strip() == "hi"


def test_the_public_host_falls_back_to_the_servers_helo_name(tmp_path: Path) -> None:
    app_env = tmp_path / "pyexchange.env"
    app_env.write_text("PYEXCHANGE_HELO_NAME=mail.example.org\n", encoding="utf-8")
    s = Settings.from_env(
        {"PYX_OPS_ENV": str(tmp_path / "none.env"), "PYX_OPS_APP_ENV_FILE": str(app_env)}
    )
    assert s.public_host == "mail.example.org"
    s = Settings.from_env(
        {
            "PYX_OPS_ENV": str(tmp_path / "none.env"),
            "PYX_OPS_APP_ENV_FILE": str(app_env),
            "PYX_OPS_PUBLIC_HOST": "mx.example.net",
        }
    )
    assert s.public_host == "mx.example.net"
