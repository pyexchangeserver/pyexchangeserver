"""``scripts/web_dev_instance.py``: refusals, the clean environment, the sink, a real start."""

from __future__ import annotations

import importlib.util
import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from dataclasses import replace
from pathlib import Path
from types import ModuleType

import aiosmtplib
import pytest
from sqlalchemy import func, select

from pyexchangeserver.smtp.outbound import Disposition, smarthost_sender
from pyexchangeserver.store import (
    Item,
    User,
    create_db_engine,
    create_session_factory,
    session_scope,
)

TMP = Path(tempfile.gettempdir()).resolve()
#: A child's whole environment. Windows cannot start a socket without SYSTEMROOT, and a child
#: without TEMP/TMP picks a different temp directory than this test's, so the script would refuse
#: the test's ``--dir`` ("not a directory under ...").
CLEAN_ENV = {"PATH": "/usr/bin:/bin"} | (
    {key: os.environ[key] for key in ("SYSTEMROOT", "TEMP", "TMP") if key in os.environ}
    if sys.platform == "win32"
    else {}
)
#: A Windows console process is stopped by CTRL_BREAK, sent to its own process group.
NEW_GROUP = (
    {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if sys.platform == "win32" else {}
)
STOP = signal.CTRL_BREAK_EVENT if sys.platform == "win32" else signal.SIGTERM
SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "web_dev_instance.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("web_dev_instance", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["web_dev_instance"] = module
    spec.loader.exec_module(module)
    return module


dev = _load()


def free_ports(count: int) -> list[int]:
    sockets = [socket.socket() for _ in range(count)]
    try:
        for s in sockets:
            s.bind(("127.0.0.1", 0))
        return [s.getsockname()[1] for s in sockets]
    finally:
        for s in sockets:
            s.close()


def test_the_default_environment_is_accepted() -> None:
    env = dev.build_environment(dev.Settings())
    assert dev.refusals(env) == []


def test_the_environment_is_an_explicit_list() -> None:
    env = dev.build_environment(dev.Settings())
    allowed = {"PATH", "HOME", "LANG", "PYTHONUNBUFFERED", "SSL_CERT_FILE"}
    if sys.platform == "win32":
        allowed.add("SYSTEMROOT")  # winsock cannot start without it; the product adds it there only
    assert set(env) <= allowed | {key for key in env if key.startswith("PYEXCHANGE_")}
    assert env["PYEXCHANGE_WEB_DEV"] == "1"
    assert env["PYEXCHANGE_RSPAMD_URL"] == ""
    assert env["PYEXCHANGE_SMARTHOST"] == "127.0.0.1:18025"
    assert Path(env["HOME"]).is_relative_to(TMP)


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({"PYEXCHANGE_DATABASE_URL": "sqlite+pysqlite:////var/lib/x.db"}, "under the temp"),
        ({"PYEXCHANGE_DATABASE_URL": "sqlite+pysqlite:////srv/x.db"}, "under the temp"),
        ({"PYEXCHANGE_DATABASE_URL": "sqlite+pysqlite:////tmp/../etc/x.db"}, "under the temp"),
        ({"PYEXCHANGE_DATABASE_URL": "sqlite+pysqlite:///relative.db"}, "under the temp"),
        ({"PYEXCHANGE_DATABASE_URL": "postgresql://h/db"}, "SQLite"),
        ({"PYEXCHANGE_SMARTHOST": "smtp.example.com:587"}, "SMARTHOST"),
        ({"PYEXCHANGE_SMARTHOST": ""}, "SMARTHOST"),
        ({"PYEXCHANGE_SMARTHOST": "127.0.0.1:587"}, "SMARTHOST"),
        ({"PYEXCHANGE_RSPAMD_URL": "http://127.0.0.1:11334"}, "RSPAMD"),
        ({"PYEXCHANGE_HTTP_HOST": "0.0.0.0"}, "HTTP_HOST"),
        ({"PYEXCHANGE_SMTP_HOST": "::"}, "SMTP_HOST"),
        ({"PYEXCHANGE_WEB_HOST": "172.17.0.1"}, "WEB_HOST"),
        ({"PYEXCHANGE_MSA_HOST": "10.0.0.1"}, "MSA_HOST"),
        ({"PYEXCHANGE_HTTP_PORT": "8443"}, "HTTP_PORT"),
        ({"PYEXCHANGE_SMTP_PORT": "25"}, "SMTP_PORT"),
        ({"PYEXCHANGE_MSA_SUBMISSION_PORT": "587"}, "MSA_SUBMISSION_PORT"),
        ({"PYEXCHANGE_MSA_SMTPS_PORT": "465"}, "MSA_SMTPS_PORT"),
        ({"PYEXCHANGE_WEB_PORT": "8444"}, "WEB_PORT"),
        ({"PYEXCHANGE_WEB_PORT": "80"}, "WEB_PORT"),
        ({"PYEXCHANGE_WEB_PORT": "abc"}, "WEB_PORT"),
        ({"PYEXCHANGE_WEB_DEV": "0"}, "WEB_DEV"),
        ({"PYEXCHANGE_TLS_CERT": "/etc/x.pem"}, "TLS"),
        ({"PYEXCHANGE_WEB_PORT": "18443"}, "own port"),  # the same as HTTP_PORT
    ],
)
def test_each_refusal(change: dict[str, str], expected: str) -> None:
    env = {**dev.build_environment(dev.Settings()), **change}
    problems = dev.refusals(env)
    assert problems, change
    assert any(expected in problem for problem in problems), problems


def test_a_missing_variable_is_refused_not_defaulted() -> None:
    env = dev.build_environment(dev.Settings())
    del env["PYEXCHANGE_RSPAMD_URL"]
    env.pop("PYEXCHANGE_WEB_HOST")
    problems = dev.refusals(env)
    assert any("WEB_HOST" in p for p in problems)


def test_the_directory_must_be_under_tmp_and_either_empty_or_ours(tmp_path: Path) -> None:
    for bad in (
        Path("/"),
        TMP,
        Path("/srv/x"),
        Path("/var/tmp/x"),
        TMP / ".." / "etc" / "x",
    ):
        with pytest.raises(SystemExit):
            dev.prepare_directory(bad)
    strange = TMP / f"web-dev-test-{time.monotonic_ns()}"
    strange.mkdir()
    (strange / "precious.txt").write_text("keep me", encoding="utf-8")
    try:
        with pytest.raises(SystemExit):
            dev.prepare_directory(strange)
        assert (strange / "precious.txt").read_text(encoding="utf-8") == "keep me"
    finally:
        (strange / "precious.txt").unlink()
        strange.rmdir()


def test_a_previous_instance_directory_is_replaced() -> None:
    directory = TMP / f"web-dev-test-{time.monotonic_ns()}"
    try:
        dev.prepare_directory(directory)
        (directory / "old.db").write_text("old", encoding="utf-8")
        dev.prepare_directory(directory)
        assert sorted(p.name for p in directory.iterdir()) == [dev.MARKER]
    finally:
        import shutil

        shutil.rmtree(directory, ignore_errors=True)


def test_main_refuses_a_bad_setting_before_creating_anything(
    capsys: pytest.CaptureFixture[str],
) -> None:
    target = TMP / f"web-dev-test-{time.monotonic_ns()}"
    code = dev.main(["--dir", str(target), "--web-port", "8444"])
    assert code == 2 and not target.exists()
    assert "WEB_PORT" in capsys.readouterr().err


def test_seeding_makes_two_users_with_mail_and_throwaway_passwords() -> None:
    directory = TMP / f"web-dev-test-{time.monotonic_ns()}"
    try:
        dev.prepare_directory(directory)
        settings = dev.Settings(directory=directory)
        first = dev.seed(settings)
        assert set(first) == set(dev.USERS) and all(a.endswith("@example.invalid") for a in first)
        assert all(len(password) >= 12 for password in first.values())
        engine = create_db_engine(f"sqlite+pysqlite:///{settings.database}")
        factory = create_session_factory(engine)
        with session_scope(factory) as session:
            assert session.scalar(select(func.count()).select_from(User)) == 2
            subjects = {item.subject for item in session.scalars(select(Item)) if item.subject}
            assert {"Welcome to the dev instance", "A second message"} <= subjects
        engine.dispose()
        dev.prepare_directory(directory)
        assert dev.seed(settings) != first  # new random passwords every start
    finally:
        import shutil

        shutil.rmtree(directory, ignore_errors=True)


async def test_the_sink_takes_a_relayed_message_over_starttls_and_files_it(
    tmp_path: Path,
) -> None:
    sink_port = free_ports(1)[0]
    settings = replace(dev.Settings(directory=tmp_path), sink_port=sink_port)
    sink = dev.start_sink(settings)
    try:
        import ssl

        context = ssl.create_default_context(cafile=str(settings.sink_ca))
        send = smarthost_sender("127.0.0.1", sink_port, tls_context=context)
        outcome = await send(
            "me@example.invalid", ["you@example.invalid"], b"Subject: hi\r\n\r\nbody\r\n"
        )
        assert outcome is not None and all(
            o.disposition is Disposition.ACCEPTED for o in outcome.values()
        )
        (filed,) = sorted(settings.sink_directory.iterdir())
        content = filed.read_bytes()
        assert b"X-Sink-To: you@example.invalid" in content and b"Subject: hi" in content
        # The server process relays with the system trust store, which SSL_CERT_FILE points at
        # the sink's CA (what build_environment sets): the same call, in a clean interpreter.
        relay = (
            "import asyncio\n"
            "from pyexchangeserver.smtp.outbound import smarthost_sender\n"
            f"send = smarthost_sender('127.0.0.1', {sink_port})\n"
            "out = asyncio.run(send('me@example.invalid', ['you@example.invalid'],"
            " b'Subject: second\\r\\n\\r\\ny\\r\\n'))\n"
            "print(sorted(o.disposition.value for o in out.values()))\n"
        )
        env = dict(CLEAN_ENV)
        trusted = subprocess.run(  # noqa: S603
            [sys.executable, "-c", relay],
            env={**env, "SSL_CERT_FILE": str(settings.sink_ca)},
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert trusted.stdout.strip() == "['accepted']", trusted.stderr
        assert len(list(settings.sink_directory.iterdir())) == 2
        # ...and without that CA the relay cannot even start TLS: it is the ONLY trust given.
        with pytest.raises((aiosmtplib.SMTPException, OSError)):
            await smarthost_sender("127.0.0.1", sink_port)(
                "me@example.invalid", ["you@example.invalid"], b"Subject: x\r\n\r\ny\r\n"
            )
    finally:
        sink.stop()


def test_a_real_instance_starts_serves_and_stops() -> None:
    """Start the script for real: clean environment, loopback ports, the web UI answers."""
    directory = TMP / f"web-dev-test-{time.monotonic_ns()}"
    http, web_port, sink, smtp, msa = free_ports(5)
    process = subprocess.Popen(  # noqa: S603
        [
            sys.executable,
            str(SCRIPT),
            "--dir",
            str(directory),
            "--http-port",
            str(http),
            "--web-port",
            str(web_port),
            "--sink-port",
            str(sink),
            "--smtp-port",
            str(smtp),
            "--msa-port",
            str(msa),
        ],  # fmt: skip
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=CLEAN_ENV,
        **NEW_GROUP,
    )
    try:
        assert process.stdout is not None
        banner: list[str] = []
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline and not any("alice@" in line for line in banner):
            line = process.stdout.readline()
            if not line:
                break
            banner.append(line)
        text = "".join(banner)
        if f"http://127.0.0.1:{web_port}/" not in text:
            if process.poll() is None:
                process.kill()
            err = process.stderr.read() if process.stderr else ""
            raise AssertionError(f"stdout: {text!r}\nstderr: {err}")
        assert "alice@example.invalid" in text
        base = f"http://127.0.0.1:{web_port}"
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor())
        with opener.open(f"{base}/", timeout=10) as response:  # sent to the sign-in page
            sign_in_page = response.read().decode()
            assert response.status == 200 and response.url == f"{base}/signin"
            assert response.headers["Content-Security-Policy"].startswith("default-src 'self'")
        assert "Your apps" not in sign_in_page
        token = re.search(r'name="csrf_token" value="([0-9a-f]+)"', sign_in_page)
        assert token
        (password,) = re.findall(r"alice@example\.invalid\s+(\S+)", text)
        form = urllib.parse.urlencode(
            {
                "csrf_token": token.group(1),
                "username": "alice@example.invalid",
                "password": password,
            }
        ).encode()
        request = urllib.request.Request(  # noqa: S310
            f"{base}/signin", data=form, headers={"Origin": base}
        )
        with opener.open(request, timeout=10) as response:  # the seeded account signs in
            page = response.read().decode()
            assert response.status == 200 and response.url == f"{base}/"
        assert "Your apps" in page and "alice@example.invalid" in page
        with urllib.request.urlopen(f"http://127.0.0.1:{web_port}/dev/spike", timeout=10) as spike:  # noqa: S310
            assert spike.status == 200
        with socket.create_connection(("127.0.0.1", http), timeout=5):
            pass  # EAS/EWS listener is up too
    finally:
        process.send_signal(STOP)
        try:
            process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        import shutil

        shutil.rmtree(directory, ignore_errors=True)
    assert process.returncode is not None
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", web_port), timeout=1).close()
