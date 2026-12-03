"""The admin helper's schemas and verbs: hostile requests in every field, and what each
component verb does, refuses and returns."""

from __future__ import annotations

import http.server
import json
import os
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

import pyx_admin_helper as helper
from pyexchangeserver.adminops import helperclient as hc

from .admin_helper_env import Box, call, make_box, running


@pytest.fixture
def box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Box]:
    b = make_box(tmp_path, monkeypatch)
    yield b
    b.listener.close()


@pytest.fixture
def sock_path(tmp_path: Path) -> Path:
    return tmp_path / "h.sock"


@pytest.fixture
def served(box: Box, sock_path: Path) -> Iterator[Box]:
    with running(box.cfg, sock_path):
        yield box


SCRIPT = Path(helper.__file__)
OPS = SCRIPT.parent

# --------------------------------------------------------------------------- #
# the schema: hostile values in every field
# --------------------------------------------------------------------------- #

HOSTILE = [
    "../../etc/passwd",
    "..",
    "/etc/shadow",
    "a;rm -rf /",
    "a && id",
    "$(id)",
    "`id`",
    "a|b",
    "a b",
    "a\nb",
    "a\x00b",
    "-rf",
    "--help",
    "x'y",
    'x"y',
    "${HOME}",
    "https://x.invalid/../../etc/passwd",
    "https://x.invalid/a?b=c",
    "https://x.invalid/a#frag",
    "https://x.invalid:99999999/a",
    "https://user:pw@x.invalid/a",
    "file:///etc/passwd",
    "http://x.invalid",
    "https://x.invalid/\n",
    "https://x_y.invalid",
    "https://-x.invalid",
    "",
    "é" * 5,
    "a" * 3000,
    123,
    None,
    ["a"],
    {"a": 1},
    True,
]

GOOD = {
    "alerts-configure": {
        "ntfy_server": "https://ntfy.invalid",
        "ntfy_topic": "topic-1",
        "healthcheck_url": "https://hc.invalid/ping/abc",
        "overwrite": True,
    },
    "backup-configure": {
        "endpoint": "https://s3.invalid",
        "bucket": "my-bucket",
        "access_key_id": "AKIAEXAMPLE123",
        "secret_access_key": "abc/DEF+123=ghi",
        "overwrite": True,
    },
    "journal": {"unit": "pyexchangeserver", "level": "info", "lines": 50},
}
STRING_FIELDS = [
    (v, f) for v, args in GOOD.items() for f in args if f != "overwrite" and f != "lines"
]


@pytest.mark.parametrize("verb,field", STRING_FIELDS, ids=[f"{v}.{f}" for v, f in STRING_FIELDS])
def test_hostile_strings_in_every_field_are_refused_and_do_nothing(
    served: Box, sock_path: Path, verb: str, field: str
) -> None:
    before = sorted(p.name for p in served.root.rglob("*") if p.is_file())
    for bad in HOSTILE:
        if field == "healthcheck_url" and bad == "":
            continue  # empty = not given
        if field == "secret_access_key" and bad == "/etc/shadow":
            continue  # '/' is legal in an S3 secret; it is only ever file content, never a path
        args = {**GOOD[verb], field: bad}
        reply = call(sock_path, verb, args)
        assert reply["ok"] is False and reply["error"] == "bad_request", (verb, field, bad)
    assert sorted(p.name for p in served.root.rglob("*") if p.is_file()) == before
    assert not any(line.startswith("journalctl") for line in served.log)


def test_good_values_pass_the_same_schemas(served: Box, sock_path: Path) -> None:
    assert call(sock_path, "alerts-configure", GOOD["alerts-configure"])["ok"] is True
    assert call(sock_path, "backup-configure", GOOD["backup-configure"])["ok"] is True
    assert call(sock_path, "journal", GOOD["journal"])["ok"] is True


@pytest.mark.parametrize("lines", [0, -1, 501, 10**9, "50", 50.0, 5.5, True, None, [50]])
def test_journal_line_count_is_a_bounded_integer(
    served: Box, sock_path: Path, lines: object
) -> None:
    reply = call(sock_path, "journal", {"unit": "pyexchangeserver", "lines": lines})
    assert reply["error"] == "bad_request"
    assert not any(line.startswith("journalctl") for line in served.log)


@pytest.mark.parametrize("overwrite", ["true", 1, 0, None, "yes"])
def test_booleans_are_booleans(served: Box, sock_path: Path, overwrite: object) -> None:
    reply = call(
        sock_path, "alerts-configure", {**GOOD["alerts-configure"], "overwrite": overwrite}
    )
    assert reply["error"] == "bad_request"


@pytest.mark.parametrize(
    "unit",
    ["sshd", "pyexchangeserver.service", "../x", "docker", "-u", "pyexchangeserver;id", "*", ""],
)
def test_journal_units_are_a_fixed_list(served: Box, sock_path: Path, unit: str) -> None:
    assert call(sock_path, "journal", {"unit": unit})["error"] == "bad_request"


@pytest.mark.parametrize("verb", [v for v in helper.VERBS if v not in GOOD and v != "journal"])
def test_verbs_without_arguments_refuse_any(served: Box, sock_path: Path, verb: str) -> None:
    reply = call(sock_path, verb, {"path": "/etc/passwd"})
    assert reply["error"] == "bad_request"


@pytest.mark.parametrize("verb", list(GOOD))
def test_extra_and_missing_fields_are_refused(served: Box, sock_path: Path, verb: str) -> None:
    assert call(sock_path, verb, {**GOOD[verb], "path": "/etc/passwd"})["error"] == "bad_request"
    for name in [
        n
        for n in GOOD[verb]
        if n
        in (
            "ntfy_server",
            "ntfy_topic",
            "endpoint",
            "bucket",
            "access_key_id",
            "secret_access_key",
            "unit",
        )
    ]:
        args = {k: v for k, v in GOOD[verb].items() if k != name}
        assert call(sock_path, verb, args)["error"] == "bad_request", name


def test_no_verb_runs_a_shell_or_takes_a_path() -> None:
    src = SCRIPT.read_text(encoding="utf-8")
    assert "shell=True" not in src and "os.system" not in src and "os.popen" not in src
    for verb in helper.VERBS.values():
        for name, spec in verb.schema.items():
            assert "path" not in name and "file" not in name and "dir" not in name, name
            if spec.kind == "str":
                assert spec.pattern is not None  # every string has a pattern


def test_patterns_reject_a_trailing_newline() -> None:
    # fullmatch, never $: "abc\n" must not match
    for pat in (
        helper.TOPIC_RE,
        helper.BUCKET_RE,
        helper.ACCESS_KEY_RE,
        helper.ORIGIN_RE,
        helper.URL_RE,
    ):
        assert pat.fullmatch("abc-def12\n") is None


def test_the_helper_script_is_standard_library_only() -> None:
    done = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            f"import sys; sys.path.insert(0, {str(OPS)!r}); import pyx_admin_helper; "
            "bad=[m for m in sys.modules if m.split('.')[0] in "
            "('pyxops','pyexchangeserver','yaml','boto3','dns','aiohttp')]; print(bad)",
        ],
        capture_output=True,
        text=True,
    )
    assert done.stdout.strip() == "[]", done.stderr
    assert "pyxops" not in "".join(
        ln
        for ln in SCRIPT.read_text(encoding="utf-8").splitlines()
        if ln.startswith(("import ", "from "))
    )


def test_the_client_has_a_timeout_for_exactly_the_helper_verbs() -> None:
    assert set(hc.TIMEOUTS) == set(helper.VERBS)


def test_every_call_is_logged_and_no_value_reaches_the_log(
    served: Box, sock_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    call(sock_path, "alerts-configure", GOOD["alerts-configure"])
    call(sock_path, "backup-configure", GOOD["backup-configure"])
    time.sleep(0.2)
    err = capsys.readouterr().err
    assert f"verb=alerts-configure uid={os.getuid()} outcome=ok" in err
    assert "verb=backup-configure" in err
    for secret in ("topic-1", "ntfy.invalid", "AKIAEXAMPLE123", "abc/DEF+123=ghi", "my-bucket"):
        assert secret not in err


# --------------------------------------------------------------------------- #
# files: 0600, atomic, never overwritten unless told
# --------------------------------------------------------------------------- #

NTFY = {"ntfy_server": "https://ntfy.example.invalid", "ntfy_topic": "my-topic-9"}
S3: dict[str, Any] = {
    "endpoint": "https://s3.example.invalid:9000",
    "bucket": "bucket-1",
    "access_key_id": "AKIAEXAMPLE123",
    "secret_access_key": "abc/DEF+123=ghi",
}


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_alerts_configure_writes_ntfy_env_0600(served: Box, sock_path: Path) -> None:
    reply = call(
        sock_path, "alerts-configure", {**NTFY, "healthcheck_url": "https://hc.invalid/ping/abc-1"}
    )
    assert reply["ok"] and reply["data"]["written"] is True
    path = served.cfg.ntfy_env
    assert mode(path) == 0o600
    assert helper.read_env_file(path) == {
        "PYX_NTFY_URL": "https://ntfy.example.invalid/my-topic-9",
        "PYX_HEALTHCHECK_URL": "https://hc.invalid/ping/abc-1",
    }
    assert [p.name for p in path.parent.iterdir()] == ["ntfy.env"]  # no temp file left
    assert "my-topic-9" not in json.dumps(reply)


def test_alerts_configure_refuses_to_overwrite_existing_config(
    served: Box, sock_path: Path
) -> None:
    served.cfg.backup_dir.mkdir(parents=True)
    served.cfg.ntfy_env.write_text("PYX_NTFY_URL=https://old.invalid/oldtopic\n", encoding="utf-8")
    reply = call(sock_path, "alerts-configure", NTFY)
    assert reply["ok"] is False and reply["error"] == "exists"
    assert (
        served.cfg.ntfy_env.read_text(encoding="utf-8")
        == "PYX_NTFY_URL=https://old.invalid/oldtopic\n"
    )
    assert call(sock_path, "alerts-configure", {**NTFY, "overwrite": False})["error"] == "exists"


def test_alerts_configure_overwrite_replaces_the_url_and_keeps_the_healthcheck(
    served: Box, sock_path: Path
) -> None:
    served.cfg.backup_dir.mkdir(parents=True)
    served.cfg.ntfy_env.write_text(
        "PYX_NTFY_URL=https://old.invalid/oldtopic\nPYX_HEALTHCHECK_URL=https://hc.invalid/ping/keep\n",
        encoding="utf-8",
    )
    served.cfg.ntfy_env.chmod(0o644)
    assert call(sock_path, "alerts-configure", {**NTFY, "overwrite": True})["ok"]
    env = helper.read_env_file(served.cfg.ntfy_env)
    assert env["PYX_NTFY_URL"] == "https://ntfy.example.invalid/my-topic-9"
    assert env["PYX_HEALTHCHECK_URL"] == "https://hc.invalid/ping/keep"
    assert mode(served.cfg.ntfy_env) == 0o600


def test_an_empty_existing_file_counts_as_not_configured(served: Box, sock_path: Path) -> None:
    served.cfg.backup_dir.mkdir(parents=True)
    served.cfg.ntfy_env.write_text("", encoding="utf-8")
    assert call(sock_path, "alerts-configure", NTFY)["ok"]


def test_backup_configure_generates_the_key_once_and_returns_it_once(
    served: Box, sock_path: Path
) -> None:
    reply = call(sock_path, "backup-configure", S3)
    assert reply["ok"] and reply["data"]["ssec_key_generated"] is True
    key = reply["data"]["ssec_key"]
    import base64

    assert len(base64.b64decode(key, validate=True)) == 32
    assert (
        served.cfg.ssec_key.read_text(encoding="utf-8") == key + "\n"
        and mode(served.cfg.ssec_key) == 0o600
    )
    env = helper.read_env_file(served.cfg.s3_env)
    assert env == {
        "LITESTREAM_ACCESS_KEY_ID": "AKIAEXAMPLE123",
        "LITESTREAM_SECRET_ACCESS_KEY": "abc/DEF+123=ghi",
        "PYX_BACKUP_BUCKET": "bucket-1",
        "PYX_BACKUP_ENDPOINT": "https://s3.example.invalid:9000",
    }
    assert mode(served.cfg.s3_env) == 0o600 and mode(served.cfg.backup_dir) == 0o700
    # a second configure: refused, and the key is neither shown nor changed
    again = call(sock_path, "backup-configure", S3)
    assert again["error"] == "exists" and key not in json.dumps(again)
    # with overwrite the S3 settings change, the key does not, and it is not returned again
    third = call(sock_path, "backup-configure", {**S3, "bucket": "bucket-2", "overwrite": True})
    assert (
        third["ok"]
        and third["data"]["ssec_key_generated"] is False
        and "ssec_key" not in third["data"]
    )
    assert served.cfg.ssec_key.read_text(encoding="utf-8") == key + "\n"
    assert helper.read_env_file(served.cfg.s3_env)["PYX_BACKUP_BUCKET"] == "bucket-2"


def test_a_refused_backup_configure_creates_no_key(served: Box, sock_path: Path) -> None:
    served.cfg.backup_dir.mkdir(parents=True)
    served.cfg.s3_env.write_text("PYX_BACKUP_BUCKET=old\n", encoding="utf-8")
    assert call(sock_path, "backup-configure", S3)["error"] == "exists"
    assert not served.cfg.ssec_key.exists()


def test_an_existing_key_is_never_replaced(served: Box, sock_path: Path) -> None:
    served.cfg.backup_dir.mkdir(parents=True)
    served.cfg.ssec_key.write_text(
        "QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVowMTIzNDU=\n", encoding="utf-8"
    )
    reply = call(sock_path, "backup-configure", S3)
    assert reply["ok"] and reply["data"]["ssec_key_generated"] is False
    assert (
        served.cfg.ssec_key.read_text(encoding="utf-8")
        == "QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVowMTIzNDU=\n"
    )


def test_the_client_returns_the_new_key_as_a_secret_once(served: Box, sock_path: Path) -> None:
    import asyncio

    async def go() -> tuple[hc.ComponentResult, hc.ComponentResult]:
        client = hc.HelperClient(str(sock_path))
        first = await client.backup_configure(**S3)
        with pytest.raises(hc.HelperRefused) as exc:
            await client.backup_configure(**S3)
        assert exc.value.code == "exists"
        second = await client.backup_configure(**S3, overwrite=True)
        return first, second

    first, second = asyncio.run(go())
    assert first.secret and "ssec_key" not in first.data
    assert second.secret is None


# --------------------------------------------------------------------------- #
# alerts-test
# --------------------------------------------------------------------------- #


class _Ntfy(http.server.BaseHTTPRequestHandler):
    seen: list[tuple[str, bytes]] = []
    status = 200

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        _Ntfy.seen.append((self.path, self.rfile.read(length)))
        self.send_response(_Ntfy.status)
        self.end_headers()

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        pass


@pytest.fixture
def ntfy_server() -> Iterator[int]:
    _Ntfy.seen = []
    _Ntfy.status = 200
    srv = http.server.HTTPServer(("127.0.0.1", 0), _Ntfy)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1]
    srv.shutdown()


def test_alerts_test_posts_one_message_to_the_configured_topic(
    served: Box, sock_path: Path, ntfy_server: int
) -> None:
    served.cfg.backup_dir.mkdir(parents=True)
    served.cfg.ntfy_env.write_text(
        f"PYX_NTFY_URL=http://127.0.0.1:{ntfy_server}/secret-topic\n", encoding="utf-8"
    )
    reply = call(sock_path, "alerts-test")
    assert reply["ok"] and reply["data"]["sent"] is True
    assert [p for p, _ in _Ntfy.seen] == ["/secret-topic"]
    assert "secret-topic" not in json.dumps(reply)


def test_alerts_test_reports_a_rejecting_server_and_an_unreachable_one(
    served: Box, sock_path: Path, ntfy_server: int
) -> None:
    served.cfg.backup_dir.mkdir(parents=True)
    served.cfg.ntfy_env.write_text(
        f"PYX_NTFY_URL=http://127.0.0.1:{ntfy_server}/t-opic\n", encoding="utf-8"
    )
    _Ntfy.status = 500
    reply = call(sock_path, "alerts-test")
    assert reply["ok"] is False and reply["error"] == "failed"
    served.cfg.ntfy_env.write_text("PYX_NTFY_URL=http://127.0.0.1:1/t-opic\n", encoding="utf-8")
    assert call(sock_path, "alerts-test")["error"] == "failed"


def test_alerts_test_without_config_is_not_configured(served: Box, sock_path: Path) -> None:
    assert call(sock_path, "alerts-test")["error"] == "not_configured"


# --------------------------------------------------------------------------- #
# rspamd
# --------------------------------------------------------------------------- #


def test_rspamd_enable_runs_the_script_and_returns_the_password(
    served: Box, sock_path: Path
) -> None:
    reply = call(sock_path, "rspamd-enable")
    assert reply["ok"] and reply["data"]["enabled"] is True and reply["data"]["docker"] is True
    assert reply["data"]["password"] == "rspamd-controller-pass-123"
    assert "rspamd-script" in served.log


def test_rspamd_enable_without_docker_is_a_normal_answer(box: Box, sock_path: Path) -> None:
    import dataclasses

    cfg = dataclasses.replace(box.cfg, docker=str(box.root / "no-such-docker"))
    with running(cfg, sock_path):
        for verb in ("rspamd-enable", "rspamd-disable"):
            reply = call(sock_path, verb)
            assert reply["ok"] is True and reply["data"]["docker"] is False, verb
        assert "docker" in call(sock_path, "rspamd-enable")["message"].lower()
        assert call(sock_path, "status")["data"]["docker"] is False
    assert "rspamd-script" not in box.log


def test_rspamd_enable_failure_is_an_error_without_secrets(served: Box, sock_path: Path) -> None:
    served.set("script_fails")
    reply = call(sock_path, "rspamd-enable")
    assert (
        reply["ok"] is False
        and reply["error"] == "failed"
        and "docker build failed" in reply["message"]
    )


def test_rspamd_disable_stops_the_three_containers_by_name(served: Box, sock_path: Path) -> None:
    assert call(sock_path, "rspamd-disable")["ok"]
    assert "docker stop rspamd rspamd-redis rspamd-unbound" in served.log
    served.set("fail_docker")
    assert call(sock_path, "rspamd-disable")["error"] == "failed"


async def test_client_marks_docker_missing_and_hands_over_the_password(
    box: Box, sock_path: Path
) -> None:
    import dataclasses

    with running(box.cfg, sock_path):
        res = await hc.HelperClient(str(sock_path)).rspamd_enable()
        assert res.secret == "rspamd-controller-pass-123" and not res.docker_missing
    cfg = dataclasses.replace(box.cfg, docker=str(box.root / "none"))
    with running(cfg, sock_path):
        res = await hc.HelperClient(str(sock_path)).rspamd_enable()
        assert res.docker_missing and res.secret is None


# --------------------------------------------------------------------------- #
# monitor, backup units
# --------------------------------------------------------------------------- #


def test_monitor_enable_and_disable(served: Box, sock_path: Path) -> None:
    assert call(sock_path, "monitor-enable")["ok"] and call(sock_path, "monitor-disable")["ok"]
    assert "systemctl enable --now pyx-monitor.timer" in served.log
    assert "systemctl disable --now pyx-monitor.timer" in served.log
    served.set("fail_units")
    assert call(sock_path, "monitor-enable")["error"] == "failed"


def test_backup_enable_needs_the_configuration_first(served: Box, sock_path: Path) -> None:
    reply = call(sock_path, "backup-enable")
    assert reply["error"] == "not_configured" and "s3.env" in reply["message"]
    assert not any("enable" in line for line in served.log)
    assert call(sock_path, "backup-configure", S3)["ok"]
    assert call(sock_path, "backup-enable")["ok"]
    assert (
        "systemctl enable --now litestream.service pyx-config-backup.timer pyx-restore-drill.timer"
        in served.log
    )
    assert call(sock_path, "backup-disable")["ok"]
    assert (
        "systemctl disable --now litestream.service pyx-config-backup.timer pyx-restore-drill.timer"
        in served.log
    )


def test_backup_enable_says_plainly_when_litestream_is_not_installed(
    served: Box, sock_path: Path
) -> None:
    assert call(sock_path, "backup-configure", S3)["ok"]
    (served.shim / "litestream").unlink()
    reply = call(sock_path, "backup-enable")
    assert reply["error"] == "litestream_missing"
    assert "github.com/benbjohnson/litestream/releases" in reply["message"]
    assert "--litestream-bin" in reply["message"]
    assert not any("enable" in line for line in served.log)
    status = call(sock_path, "status")
    assert status["data"]["configured"]["litestream"] is False


# --------------------------------------------------------------------------- #
# journal
# --------------------------------------------------------------------------- #


def test_journal_runs_a_fixed_command_for_a_fixed_unit(served: Box, sock_path: Path) -> None:
    (served.shim / "journal.txt").write_text(
        "2026-11-06T10:00:00+0000 host pyexchangeserver[1]: up\n", encoding="utf-8"
    )
    reply = call(sock_path, "journal", {"unit": "litestream", "level": "err", "lines": 25})
    assert reply["ok"] and reply["data"]["lines"] == [
        "2026-11-06T10:00:00+0000 host pyexchangeserver[1]: up"
    ]
    assert "journalctl -u litestream -p err -n 25 --no-pager -o short-iso" in served.log
    call(sock_path, "journal", {"unit": "pyexchangeserver"})
    assert "journalctl -u pyexchangeserver -p info -n 100 --no-pager -o short-iso" in served.log


def test_journal_accepts_the_largest_count_and_no_more_lines_than_asked(
    served: Box, sock_path: Path
) -> None:
    (served.shim / "journal.txt").write_text(
        "".join(f"line {i}\n" for i in range(600)), encoding="utf-8"
    )
    reply = call(sock_path, "journal", {"unit": "pyexchangeserver", "lines": 500})
    assert reply["ok"] and len(reply["data"]["lines"]) == 500
    reply = call(sock_path, "journal", {"unit": "pyexchangeserver", "lines": 3})
    assert reply["data"]["lines"] == ["line 597", "line 598", "line 599"]


def test_journal_lines_are_scrubbed_like_pyxops_does(served: Box, sock_path: Path) -> None:
    box = served
    box.cfg.backup_dir.mkdir(parents=True)
    box.cfg.s3_env.write_text(
        "LITESTREAM_ACCESS_KEY_ID=AKIATESTACCESSKEY123\n"
        "LITESTREAM_SECRET_ACCESS_KEY=test-secret-access-key-abcdef\n",
        encoding="utf-8",
    )
    box.cfg.ntfy_env.write_text(
        "PYX_NTFY_URL=https://ntfy.invalid/very-secret-topic-xyz\n", encoding="utf-8"
    )
    box.cfg.ssec_key.write_text("QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVowMTIzNDU=\n", encoding="utf-8")
    (box.shim / "journal.txt").write_text(
        "a AKIATESTACCESSKEY123 b\n"
        "post https://ntfy.invalid/very-secret-topic-xyz failed\n"
        "key QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVowMTIzNDU= x\n"
        "srs srs-secret-value-123456 y\n"
        "pw rspamd-controller-pass-123 z\n"
        "bell \x07 esc \x1b[31m red \x00 nul\n",
        encoding="utf-8",
    )
    box.cfg.rspamd_password_file.write_text("rspamd-controller-pass-123\n", encoding="utf-8")
    text = "\n".join(call(sock_path, "journal", {"unit": "pyexchangeserver"})["data"]["lines"])
    for secret in (
        "AKIATESTACCESSKEY123",
        "very-secret-topic-xyz",
        "QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVowMTIzNDU=",
        "srs-secret-value-123456",
        "rspamd-controller-pass-123",
        "test-secret-access-key",
    ):
        assert secret not in text, secret
    assert text.count("***") >= 5
    assert "\x1b" not in text and "\x07" not in text and "\x00" not in text


def test_journal_failure_is_reported(served: Box, sock_path: Path) -> None:
    (served.shim / "journalctl").write_text(
        "#!/bin/bash\necho boom >&2\nexit 1\n", encoding="utf-8"
    )
    reply = call(sock_path, "journal", {"unit": "pyexchangeserver"})
    assert reply["ok"] is False and reply["error"] == "failed"


async def test_client_journal(served: Box, sock_path: Path) -> None:
    (served.shim / "journal.txt").write_text("one\ntwo\n", encoding="utf-8")
    res = await hc.HelperClient(str(sock_path)).journal("pyx-monitor", level="warning", lines=2)
    assert res == hc.JournalResult(unit="pyx-monitor", lines=("one", "two"))
    with pytest.raises(hc.HelperRefused):
        await hc.HelperClient(str(sock_path)).journal("sshd")


def test_status_reports_configuration_and_timers(served: Box, sock_path: Path) -> None:
    call(sock_path, "backup-configure", S3)
    data = call(sock_path, "status")["data"]
    assert data["configured"]["s3"] and data["configured"]["ssec_key"]
    assert data["timers"]["pyx-monitor.timer"] == {"active": "active", "enabled": "enabled"}
    assert "AKIAEXAMPLE123" not in json.dumps(data)
