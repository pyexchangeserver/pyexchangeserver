"""The weekly DMARC digest: the message for each outcome, failure handling, the units, the
installer -- and one end-to-end pass through the REAL ``pyexchange-admin dmarc-report`` against a
scratch database, with ntfy replaced by a loopback server (the safety net in ``conftest`` refuses
every other host, so the owner's real topic can never be reached)."""

from __future__ import annotations

import http.server
import io
import json
import subprocess
import threading
import zipfile
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import pytest

from pyxops import bundle, dmarc_digest
from pyxops.common import Completed, Settings, read_json

from .test_ops_install import INSTALL, OPS, fake_litestream

REPORTER_PLAIN = [{"org": "google.com", "reports": 3, "messages": 120}]


def summary(**over: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "mailbox": "dmarc-reports@example.org",
        "domains": ["example.org"],
        "days": 7,
        "reports": 5,
        "messages": 143,
        "dmarc_pass": 143,
        "spf_aligned": 143,
        "dkim_aligned": 140,
        "skipped": 0,
        "policy": {"p": "none", "sp": "none", "pct": "100", "adkim": "r", "aspf": "r"},
        "reporters": [
            {"org": "google.com", "reports": 3, "messages": 120},
            {"org": "Yahoo", "reports": 1, "messages": 20},
            {"org": "Outlook.com", "reports": 1, "messages": 3},
        ],
        "failing": {"messages": 0, "sources": []},
    }
    data.update(over)
    return data


# --------------------------------------------------------------------------- #
# The message
# --------------------------------------------------------------------------- #


def test_all_aligned() -> None:
    title, message, priority, tags = dmarc_digest.build_message(summary())
    assert title == "[pyx] DMARC weekly: all aligned"
    assert "143 messages from 3 reporters in 7 days" in message
    assert "google.com 120, Yahoo 20, Outlook.com 3" in message
    assert "100.0% passed DMARC" in message and "p=none" in message
    assert (priority, tags) == ("default", "white_check_mark")


def test_failing_sources_are_named_with_a_high_priority() -> None:
    failing = {
        "messages": 7,
        "sources": [
            {"ip": "203.0.113.50", "rdns": "mail.bad.example", "org": "google.com", "messages": 4},
            {"ip": "198.51.100.9", "rdns": None, "org": "Yahoo", "messages": 2},
            {"ip": "192.0.2.1", "rdns": None, "org": "Yahoo", "messages": 1},
            {"ip": "192.0.2.2", "rdns": None, "org": "Yahoo", "messages": 1},
        ],
    }
    title, message, priority, tags = dmarc_digest.build_message(
        summary(failing=failing, dmarc_pass=136)
    )
    assert title == "[pyx] DMARC weekly: 7 failing"
    assert "7 of 143 (4.9%) failed DMARC for example.org" in message
    assert "203.0.113.50 (mail.bad.example) x4; 198.51.100.9 x2; 192.0.2.1 x1 +1 more" in message
    assert "pyexchange-admin dmarc-report" in message
    assert (priority, tags) == ("high", "warning")
    assert len(message) < 500  # a phone notification, not a report


def test_no_reports_says_so_quietly() -> None:
    title, message, priority, _ = dmarc_digest.build_message(
        summary(reports=0, messages=0, reporters=[], domains=[], policy=None)
    )
    assert title == "[pyx] DMARC weekly: no reports"
    assert "last 7 days" in message and "rua=" in message
    assert priority == "low"


def test_many_reporters_are_abbreviated() -> None:
    reporters = [{"org": f"r{n}.example", "reports": 1, "messages": 100 - n} for n in range(8)]
    _, message, _, _ = dmarc_digest.build_message(summary(reporters=reporters))
    assert "r0.example 100, r1.example 99, r2.example 98 +5 more" in message


# --------------------------------------------------------------------------- #
# One run, with fakes
# --------------------------------------------------------------------------- #


class Rig:
    def __init__(self, stdout: str = "", returncode: int = 0, stderr: str = "") -> None:
        self.result = Completed(returncode, stdout, stderr)
        self.commands: list[list[str]] = []
        self.envs: list[dict[str, str]] = []
        self.sent: list[tuple[str, str, str, dict[str, Any]]] = []
        self.deliver = True

    def runner(self, cmd: list[str], **kw: Any) -> Completed:
        self.commands.append(cmd)
        self.envs.append(dict(kw.get("env") or {}))
        return self.result

    def send(self, url: str, title: str, message: str, **kw: Any) -> bool:
        self.sent.append((url, title, message, kw))
        return self.deliver


def test_run_digest_sends_one_message_and_records_the_job(box: Settings) -> None:
    rig = Rig(json.dumps(summary()))
    assert dmarc_digest.run_digest(box, runner=rig.runner, send=rig.send) == 0
    (url, title, message, kw) = rig.sent[0]
    assert len(rig.sent) == 1
    assert url == "https://ntfy.invalid/very-secret-topic-xyz"
    assert title == "[pyx] DMARC weekly: all aligned" and kw["priority"] == "default"
    cmd = rig.commands[0]
    assert cmd[0].endswith(".venv/bin/pyexchange-admin")
    assert cmd[1:] == ["dmarc-report", "--json", "--days", "7"]
    # the server's own settings reach the command (database, report address), nothing else secret
    assert rig.envs[0]["PYEXCHANGE_DATABASE_URL"].startswith("sqlite:///")
    assert "S3" not in " ".join(rig.envs[0]) and "LITESTREAM" not in " ".join(rig.envs[0])
    job = read_json(box.state_dir / "last_dmarc_digest.json")
    assert job["ok"] is True and job["last_success"] and "all aligned" in job["detail"]


def test_a_failing_report_command_alerts_once_and_exits_1(box: Settings) -> None:
    rig = Rig("", 1, "no report mailbox: pass --mailbox, set PYEXCHANGE_DMARC_REPORT_ADDRESS ...\n")
    assert dmarc_digest.run_digest(box, runner=rig.runner, send=rig.send) == 1
    assert len(rig.sent) == 1
    _, title, message, kw = rig.sent[0]
    assert title == "[pyx] DMARC digest FAILED" and "no report mailbox" in message
    assert kw["tags"] == "warning"
    job = read_json(box.state_dir / "last_dmarc_digest.json")
    assert job["ok"] is False and job["last_success"] is None


@pytest.mark.parametrize("stdout", ["not json", "[]", "null", ""])
def test_unreadable_output_is_a_failure_too(box: Settings, stdout: str) -> None:
    rig = Rig(stdout, 0)
    assert dmarc_digest.run_digest(box, runner=rig.runner, send=rig.send) == 1
    assert rig.sent[0][1] == "[pyx] DMARC digest FAILED"


def test_an_undeliverable_message_is_a_failed_job(box: Settings) -> None:
    rig = Rig(json.dumps(summary()))
    rig.deliver = False
    assert dmarc_digest.run_digest(box, runner=rig.runner, send=rig.send) == 1
    job = read_json(box.state_dir / "last_dmarc_digest.json")
    assert job["ok"] is False and "NOT delivered" in job["detail"]


def test_dry_run_prints_and_changes_nothing(
    box: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    rig = Rig(json.dumps(summary()))
    assert dmarc_digest.run_digest(box, runner=rig.runner, send=rig.send, dry_run=True) == 0
    out = capsys.readouterr().out
    assert "all aligned" in out and "not sent" in out
    assert rig.sent == [] and not (box.state_dir / "last_dmarc_digest.json").exists()
    failing = Rig("", 2, "boom")
    assert dmarc_digest.run_digest(box, runner=failing.runner, send=failing.send, dry_run=True) == 1
    assert failing.sent == []


def test_no_secret_reaches_the_message_or_the_log(
    box: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    rig = Rig("", 1, "failed with very-secret-topic-xyz and test-secret-access-key-abcdef\n")
    dmarc_digest.run_digest(box, runner=rig.runner, send=rig.send)
    _, _, message, _ = rig.sent[0]
    assert "very-secret-topic-xyz" not in message and "test-secret-access-key-abcdef" not in message
    assert "very-secret-topic-xyz" not in capsys.readouterr().out


# --------------------------------------------------------------------------- #
# End to end: the real admin command on a scratch database, a loopback ntfy
# --------------------------------------------------------------------------- #


def _report_zip(now: datetime) -> bytes:
    def rec(ip: str, count: int, dkim: str, spf: str) -> str:
        return (
            f"<record><row><source_ip>{ip}</source_ip><count>{count}</count><policy_evaluated>"
            f"<disposition>none</disposition><dkim>{dkim}</dkim><spf>{spf}</spf></policy_evaluated>"
            "</row><identifiers><header_from>example.org</header_from></identifiers><auth_results>"
            "</auth_results></record>"
        )

    xml = (
        '<?xml version="1.0"?><feedback><report_metadata><org_name>google.com</org_name>'
        "<email>noreply@google.com</email><report_id>e2e-1</report_id><date_range>"
        f"<begin>{int((now - timedelta(days=1)).timestamp())}</begin><end>{int(now.timestamp())}"
        "</end></date_range></report_metadata><policy_published><domain>example.org</domain>"
        "<p>none</p><pct>100</pct></policy_published>"
        + rec("203.0.113.25", 40, "pass", "pass")
        + rec("203.0.113.50", 2, "fail", "fail")
        + "</feedback>"
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("google.com!example.org!1!2.xml", xml)
    return buffer.getvalue()


def test_end_to_end_with_the_real_admin_command(box: Settings, tmp_path: Path) -> None:
    from pyexchangeserver.delivery import deliver
    from pyexchangeserver.store import (
        create_db_engine,
        create_session_factory,
        create_user,
        init_schema,
        session_scope,
        user_by_address,
    )

    db = tmp_path / "live.db"  # the path the box fixture's env file already names
    engine = create_db_engine(f"sqlite+pysqlite:///{db}")
    init_schema(engine)
    factory = create_session_factory(engine)
    now = datetime.now(UTC)
    message = EmailMessage()
    message["From"] = "noreply-dmarc-support@google.com"
    message["To"] = "dmarc-reports@example.org"
    message["Subject"] = "Report domain: example.org"
    message["Message-ID"] = "<e2e@google.example>"
    message.set_content("DMARC aggregate report")
    message.add_attachment(
        _report_zip(now), maintype="application", subtype="zip", filename="report.zip"
    )
    with session_scope(factory) as session:
        create_user(session, "dmarc-reports@example.org", "unused")
        user = user_by_address(session, "dmarc-reports@example.org")
        assert user is not None and user.mailbox is not None
        deliver(session, user.mailbox, message.as_bytes(), hooks=False)

    got: list[tuple[dict[str, str], bytes]] = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            got.append((dict(self.headers), self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(200)
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        (box.backup_dir / "ntfy.env").write_text(
            f"PYX_NTFY_URL=http://127.0.0.1:{srv.server_address[1]}/topic-for-the-e2e-test\n",
            encoding="utf-8",
        )
        # the admin command comes from this checkout's own environment
        admin = box.app_dir / ".venv" / "bin" / "pyexchange-admin"
        if not admin.exists():
            pytest.skip("no .venv/bin/pyexchange-admin in the checkout")
        assert dmarc_digest.run_digest(box) == 0
    finally:
        srv.shutdown()
    (headers, body) = got[0]
    text = body.decode()
    assert headers["Title"] == "[pyx] DMARC weekly: 2 failing"
    assert headers["Priority"] == "high"
    assert "42 messages from 1 reporter in 7 days" in text and "203.0.113.50 x2" in text
    assert "p=none" in text
    assert read_json(box.state_dir / "last_dmarc_digest.json")["ok"] is True


# --------------------------------------------------------------------------- #
# Units and installer
# --------------------------------------------------------------------------- #


def test_the_units_follow_the_ops_pattern() -> None:
    service = (OPS / "pyx-dmarc-digest.service").read_text(encoding="utf-8")
    assert "ExecStart=/usr/local/lib/pyx-ops/venv/bin/python -m pyxops.dmarc_digest" in service
    assert "WorkingDirectory=/usr/local/lib/pyx-ops" in service and "Type=oneshot" in service
    assert "User=root" in service
    timer = (OPS / "pyx-dmarc-digest.timer").read_text(encoding="utf-8")
    assert "OnCalendar=Mon" in timer and "Persistent=true" in timer
    assert "WantedBy=timers.target" in timer


def test_the_nightly_bundle_picks_the_new_units_up() -> None:
    import re

    for unit in ("pyx-dmarc-digest.service", "pyx-dmarc-digest.timer"):
        assert any(re.fullmatch(g.replace("*", ".*"), unit) for g in bundle.UNIT_GLOBS), unit


def test_install_lays_the_digest_out(tmp_path: Path) -> None:
    dest = tmp_path / "root"
    done = subprocess.run(
        [
            "bash",
            str(INSTALL),
            "--destdir",
            str(dest),
            "--litestream-bin",
            str(fake_litestream(tmp_path / "ls")),
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 0, done.stderr
    assert (dest / "usr/local/lib/pyx-ops/pyxops/dmarc_digest.py").is_file()
    for unit in ("pyx-dmarc-digest.service", "pyx-dmarc-digest.timer"):
        assert (dest / "etc/systemd/system" / unit).is_file()
    assert "pyx-dmarc-digest.timer" in done.stdout  # the next-steps text names it


def test_the_module_never_names_the_real_ntfy_topic_or_a_real_host() -> None:
    source = (OPS / "pyxops" / "dmarc_digest.py").read_text(encoding="utf-8")
    assert "ntfy.sh" not in source and "hc-ping" not in source
