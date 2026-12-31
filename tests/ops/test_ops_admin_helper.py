"""The admin helper: the protocol, the schema, the peer check, socket activation, the
client, and the units and installer. Verbs are tested in test_ops_admin_helper_restart.py and
test_ops_admin_helper_verbs.py."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

import pyx_admin_helper as helper
from pyexchangeserver.adminops import helperclient as hc

from .admin_helper_env import Box, call, make_box, raw_call, running
from .test_ops_install import OPS, fake_litestream, run_install
from .test_ops_unit_sandbox import SERVER_UNIT, is_under, service_section

SCRIPT = OPS / "pyx_admin_helper.py"


@pytest.fixture
def box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Box]:
    b = make_box(tmp_path, monkeypatch)
    yield b
    b.listener.close()


@pytest.fixture
def sock_path(tmp_path: Path) -> Path:
    # AF_UNIX paths are short: keep the socket directly under tmp_path
    return tmp_path / "h.sock"


@pytest.fixture
def served(box: Box, sock_path: Path):
    with running(box.cfg, sock_path):
        yield box


# --------------------------------------------------------------------------- #
# protocol
# --------------------------------------------------------------------------- #


def test_status_answers_with_the_expected_shape(served: Box, sock_path: Path) -> None:
    reply = call(sock_path, "status")
    assert reply["ok"] is True and reply["error"] is None
    data = reply["data"]
    assert data["docker"] is True
    assert data["containers"] == {"rspamd": "Up 3 hours (healthy)", "rspamd-redis": "Up 3 hours"}
    assert data["services"]["pyexchangeserver"] == "active"
    assert set(data["timers"]) == {
        "pyx-monitor.timer",
        "pyx-config-backup.timer",
        "pyx-restore-drill.timer",
    }
    assert data["restart"] is None
    assert data["configured"] == {
        "s3": False,
        "ssec_key": False,
        "ntfy": False,
        "rspamd_password": False,
        "litestream": True,  # the test box has a Litestream shim (g4b)
    }


def test_status_reads_the_monitor_state_without_leaking_it(served: Box, sock_path: Path) -> None:
    mon = served.cfg.monitor_state_dir
    mon.mkdir(parents=True)
    (mon / "monitor_state.json").write_text(
        json.dumps(
            {
                "last_run": 1700000000.0,
                "checks": {
                    "smtp-25-v4": {"fails": 3, "detail": "secret-detail"},
                    "ok": {"fails": 0},
                },
            }
        ),
        encoding="utf-8",
    )
    (mon / "last_config_backup.json").write_text(
        json.dumps(
            {
                "ok": True,
                "last_attempt": "2026-11-01T03:15:00Z",
                "last_success": "2026-11-01T03:15:00Z",
                "detail": "x",
            }
        ),
        encoding="utf-8",
    )
    data = call(sock_path, "status")["data"]
    assert data["monitor"] == {"last_run": 1700000000.0, "failing": ["smtp-25-v4"]}
    assert data["jobs"]["last_config_backup"]["ok"] is True
    assert "secret-detail" not in json.dumps(data)


def test_args_may_be_omitted_for_verbs_without_them(served: Box, sock_path: Path) -> None:
    assert raw_call(sock_path, b'{"verb":"status"}\n')["ok"] is True


def test_a_request_without_a_newline_is_read_to_eof(served: Box, sock_path: Path) -> None:
    assert raw_call(sock_path, b'{"verb":"status","args":{}}')["ok"] is True


@pytest.mark.parametrize(
    "payload",
    [
        b"",
        b"\n",
        b"not json\n",
        b"{\n",
        b"[1,2,3]\n",
        b'"status"\n',
        b"null\n",
        b"\xff\xfe\x00garbage\n",
        b'{"verb":"status","args":[]}\n',
        b'{"verb":"status","args":"x"}\n',
        b'{"verb":"status","extra":1}\n',
        b'{"verb":"status","args":{"x":1}}\n',
        b'{"args":{}}\n',
        b'{"verb":null}\n',
        b'{"verb":["status"]}\n',
        b'{"verb":"status","verb":"restart-server"}x\n',
    ],
)
def test_malformed_requests_are_refused_and_the_helper_survives(
    served: Box, sock_path: Path, payload: bytes
) -> None:
    reply = raw_call(sock_path, payload)
    assert reply["ok"] is False and reply["error"] in ("bad_request", "unknown_verb")
    assert call(sock_path, "status")["ok"] is True
    assert not any(line.startswith(("docker stop", "systemctl restart")) for line in served.log)


def test_an_oversize_request_is_refused_unread(served: Box, sock_path: Path) -> None:
    big = b'{"verb":"status","args":{"pad":"' + b"a" * 20000 + b'"}}\n'
    reply = raw_call(sock_path, big)
    assert reply["ok"] is False and reply["error"] == "bad_request"
    # exactly at the limit plus one byte of valid-looking JSON is also refused
    edge = b'{"verb":"status","args":{}}' + b" " * (helper.MAX_REQUEST_BYTES + 1 - 26)
    assert raw_call(sock_path, edge)["error"] == "bad_request"


def test_a_slow_client_is_cut_off(
    served: Box, sock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(helper, "READ_TIMEOUT_S", 0.3)
    started = time.monotonic()
    reply = raw_call(sock_path, b'{"verb":"sta', eof=False)  # never finishes, never closes
    assert reply["error"] == "bad_request" and time.monotonic() - started < 3
    assert call(sock_path, "status")["ok"] is True


def test_unknown_verbs_are_refused(served: Box, sock_path: Path) -> None:
    for verb in (
        "nope",
        "STATUS",
        "status ",
        "restart_server",
        "../status",
        "status;ls",
        "",
        "$(id)",
        "a" * 5000,
    ):
        reply = call(sock_path, verb)
        assert reply["error"] in ("unknown_verb", "bad_request"), verb
    assert served.log == [] or all(
        line.startswith(("systemctl is-active", "systemctl is-enabled", "docker ps"))
        for line in served.log
    )


def test_a_peer_whose_uid_is_not_allowed_gets_forbidden(box: Box, sock_path: Path) -> None:
    cfg = dataclasses.replace(box.cfg, allowed_uids=(os.getuid() + 1,))
    with running(cfg, sock_path):
        reply = call(sock_path, "status")
    assert reply["ok"] is False and reply["error"] == "forbidden"
    assert box.log == []


def test_every_call_is_logged_without_values(
    served: Box, sock_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    call(sock_path, "status")
    call(sock_path, "nope", {"secret": "very-secret-topic"})
    time.sleep(0.2)
    err = capsys.readouterr().err
    assert f"verb=status uid={os.getuid()} outcome=ok" in err
    assert "outcome=unknown_verb" in err
    assert "very-secret-topic" not in err


def test_the_socket_is_created_0660(served: Box, sock_path: Path) -> None:
    assert sock_path.stat().st_mode & 0o777 == 0o660


# --------------------------------------------------------------------------- #
# socket activation and --socket
# --------------------------------------------------------------------------- #


def _env(box: Box) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("LISTEN_", "PYX_HELPER_"))}
    env.update(
        SHIM_DIR=str(box.shim),
        SHIM_PWFILE=str(box.cfg.rspamd_password_file),
        PYX_HELPER_SYSTEMCTL=box.cfg.systemctl,
        PYX_HELPER_DOCKER=box.cfg.docker,
        PYX_HELPER_STATE_DIR=str(box.cfg.state_dir),
        PYX_HELPER_BACKUP_DIR=str(box.cfg.backup_dir),
        PYX_HELPER_ETC_DIR=str(box.cfg.etc_dir),
        PYX_HELPER_ENV_FILE=str(box.cfg.env_file),
        PYX_HELPER_MONITOR_STATE_DIR=str(box.cfg.monitor_state_dir),
        PYX_HELPER_ALLOWED_UIDS=str(os.getuid()),
    )
    return env


def test_socket_mode_in_a_subprocess_and_idle_exit(box: Box, sock_path: Path) -> None:
    proc = subprocess.Popen(
        [sys.executable, str(SCRIPT), "--socket", str(sock_path), "--idle-timeout", "1.5"],
        env=_env(box),
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        for _ in range(100):
            if sock_path.exists():
                break
            time.sleep(0.05)
        assert call(sock_path, "status")["ok"] is True
        assert proc.wait(timeout=10) == 0  # idle: it exits by itself
    finally:
        proc.kill()
        err = proc.stderr.read() if proc.stderr else ""
    assert "verb=status" in err


def test_systemd_style_activation_on_fd_3(box: Box, sock_path: Path) -> None:
    listener = socket.socket(socket.AF_UNIX)
    listener.bind(str(sock_path))
    listener.listen(8)

    def to_fd3() -> None:
        os.dup2(listener.fileno(), 3)

    proc = subprocess.Popen(
        [
            "bash",
            "-c",
            f"LISTEN_PID=$$ LISTEN_FDS=1 exec {sys.executable} {SCRIPT} --idle-timeout 1.5",
        ],
        env=_env(box),
        preexec_fn=to_fd3,
        pass_fds=(3,) if listener.fileno() != 3 else (),
        stderr=subprocess.PIPE,
        text=True,
    )
    listener.close()
    try:
        # the listener was bound before the process started: connecting never races with startup
        with socket.socket(socket.AF_UNIX) as s:
            s.settimeout(10)
            for _ in range(100):
                try:
                    s.connect(str(sock_path))
                    break
                except OSError:
                    time.sleep(0.05)
        assert call(sock_path, "status")["ok"] is True
        assert proc.wait(timeout=10) == 0
    finally:
        proc.kill()


def test_without_a_socket_from_systemd_it_refuses_to_start(box: Box) -> None:
    done = subprocess.run(
        [sys.executable, str(SCRIPT)], env=_env(box), capture_output=True, text=True, timeout=20
    )
    assert done.returncode != 0 and "no socket from systemd" in (done.stderr + done.stdout)
    wrong = subprocess.run(
        [sys.executable, str(SCRIPT)],
        env={**_env(box), "LISTEN_PID": "1", "LISTEN_FDS": "1"},
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert wrong.returncode != 0


def test_config_comes_from_pyx_helper_variables() -> None:
    cfg = helper.load_config(
        {
            "PYX_HELPER_PROBE_PORT": "2525",
            "PYX_HELPER_ALLOWED_UIDS": "0,33",
            "PYX_HELPER_STATE_DIR": "/x/y",
        }
    )
    assert (cfg.probe_port, cfg.allowed_uids, cfg.state_dir) == (2525, (0, 33), Path("/x/y"))
    assert helper.load_config({}).allowed_uids == (0,)


# --------------------------------------------------------------------------- #
# the client
# --------------------------------------------------------------------------- #


async def test_client_typed_status(served: Box, sock_path: Path) -> None:
    client = hc.HelperClient(str(sock_path))
    status = await client.status()
    assert isinstance(status, hc.ServerStatus)
    assert status.docker and status.services["pyexchangeserver"] == "active"
    assert status.restart is None and status.monitor_failing == ()


async def test_client_missing_socket_is_helper_unavailable(tmp_path: Path) -> None:
    with pytest.raises(hc.HelperUnavailable, match="does not exist"):
        await hc.HelperClient(str(tmp_path / "nope.sock")).status()


async def test_client_dead_socket_file_is_helper_unavailable(tmp_path: Path) -> None:
    dead = tmp_path / "dead.sock"
    s = socket.socket(socket.AF_UNIX)
    s.bind(str(dead))
    s.close()  # the file stays, nobody listens
    with pytest.raises(hc.HelperUnavailable):
        await hc.HelperClient(str(dead)).status()


@pytest.mark.parametrize("size", [300, 200_000, hc.MAX_REPLY_BYTES + 1])
async def test_client_reads_an_answer_to_its_end(tmp_path: Path, size: int) -> None:
    """An answer of more than some 36 KB comes in several pieces. The first was taken for all of
    it, and the log page said that the helper was not running."""
    path = tmp_path / "long.sock"
    answer = json.dumps({"ok": True, "data": {"lines": ["x" * 100] * (size // 104)}})
    answer += " " * (size - len(answer))

    async def helper_side(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.read()
        for start in range(0, len(answer), 50_000):
            writer.write(answer[start : start + 50_000].encode())
            await writer.drain()
            await asyncio.sleep(0.01)
        writer.close()

    async with await asyncio.start_unix_server(helper_side, str(path)):
        client = hc.HelperClient(str(path))
        if size > hc.MAX_REPLY_BYTES:
            with pytest.raises(hc.HelperUnavailable, match="no usable answer"):
                await client.call("journal")
        else:
            assert len((await client.call("journal"))["lines"]) == size // 104


def _closing_unread(path: Path, answer: bytes) -> tuple[socket.socket, threading.Thread]:
    """A helper's side that says ``answer`` as soon as a request begins to arrive, and closes
    without having read it."""
    listener = socket.socket(socket.AF_UNIX)
    listener.bind(str(path))
    listener.listen(1)

    def serve() -> None:
        connection, _ = listener.accept()
        with connection:
            connection.recv(1, socket.MSG_PEEK)
            connection.sendall(answer)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    return listener, thread


@pytest.mark.parametrize("size", [10, 2_000_000])
async def test_client_hears_a_no_that_comes_before_the_request_was_read(
    tmp_path: Path, size: int
) -> None:
    """The helper says no to an account that may not use it, and when too many ask at once, without
    reading what they want. Closing then breaks the connection right behind the answer (for a long
    request before all of it is sent), and the panel said that the helper was not running."""
    path = tmp_path / "no.sock"
    listener, thread = _closing_unread(path, b'{"ok":false,"error":"forbidden","message":"no"}\n')
    with listener:
        with pytest.raises(hc.HelperRefused) as exc:
            await hc.HelperClient(str(path)).call("status", {"filler": "x" * size})
        thread.join(10)
    assert exc.value.code == "forbidden"


@pytest.mark.parametrize("answer", [b"", b'{"ok":true,"da'])
async def test_client_says_that_the_connection_broke(tmp_path: Path, answer: bytes) -> None:
    path = tmp_path / "broke.sock"
    listener, thread = _closing_unread(path, answer)
    with listener:
        with pytest.raises(hc.HelperUnavailable, match="the helper connection broke"):
            await hc.HelperClient(str(path)).status()
        thread.join(10)


async def test_client_refusal_carries_the_code(served: Box, sock_path: Path) -> None:
    client = hc.HelperClient(str(sock_path))
    with pytest.raises(hc.HelperRefused) as exc:
        await client.call("nope")
    assert exc.value.code == "unknown_verb"
    with pytest.raises(hc.HelperRefused) as exc:
        await client.call("status", {"path": "/etc/passwd"})
    assert exc.value.code == "bad_request"


async def test_client_times_out_per_verb(tmp_path: Path) -> None:
    path = tmp_path / "slow.sock"
    s = socket.socket(socket.AF_UNIX)
    s.bind(str(path))
    s.listen(4)  # accepts into the backlog, never answers
    try:
        client = hc.HelperClient(str(path), timeouts={"status": 0.3})
        started = time.monotonic()
        with pytest.raises(hc.HelperTimeout):
            await client.status()
        assert time.monotonic() - started < 3
        assert issubclass(hc.HelperTimeout, hc.HelperUnavailable)
    finally:
        s.close()


def test_client_timeouts_make_restart_the_long_one() -> None:
    assert (
        hc.TIMEOUTS["restart-server"] == max(hc.TIMEOUTS.values())
        or hc.TIMEOUTS["restart-server"] > 2 * 60 + 90
    )
    assert hc.TIMEOUTS["restart-server"] > hc.TIMEOUTS["status"]
    assert set(hc.TIMEOUTS) >= set(helper.VERBS)


async def test_client_rejects_garbage_replies(tmp_path: Path) -> None:
    import asyncio

    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readline()
        writer.write(b"<html>no</html>")
        await writer.drain()
        writer.close()

    path = tmp_path / "bad.sock"
    server = await asyncio.start_unix_server(handler, str(path))
    try:
        with pytest.raises(hc.HelperUnavailable, match="not JSON"):
            await hc.HelperClient(str(path)).status()
    finally:
        server.close()


def test_the_client_imports_no_web_eas_or_ews() -> None:
    done = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, pyexchangeserver.adminops.helperclient; "
            "print([m for m in sys.modules if m.startswith("
            "('pyexchangeserver.web','pyexchangeserver.eas','pyexchangeserver.ews'))])",
        ],
        capture_output=True,
        text=True,
    )
    assert done.stdout.strip() == "[]", done.stderr


# --------------------------------------------------------------------------- #
# units and installer
# --------------------------------------------------------------------------- #


def test_socket_unit_is_0660_and_not_world_reachable() -> None:
    text = (OPS / "pyx-admin-helper.socket").read_text(encoding="utf-8")
    assert "ListenStream=/run/pyx-admin-helper.sock" in text
    assert "SocketMode=0660" in text and "Accept=no" in text


def test_service_unit_is_hardened_and_socket_activated() -> None:
    svc = service_section(OPS / "pyx-admin-helper.service")
    assert (
        svc["NoNewPrivileges"] == "yes"
        and svc["PrivateTmp"] == "yes"
        and svc["ProtectSystem"] == "strict"
    )
    writable = svc["ReadWritePaths"].split()
    assert "/var/lib/pyx-admin-helper" in writable and "/etc/pyexchangeserver" in writable
    assert "/" not in writable and "/etc" not in writable and "/var" not in writable
    assert svc["ExecStart"].startswith(
        "/usr/bin/python3 /usr/local/lib/pyx-ops/pyx_admin_helper.py"
    )
    assert "Requires=pyx-admin-helper.socket" in (OPS / "pyx-admin-helper.service").read_text(
        encoding="utf-8"
    )


def test_the_server_unit_lets_the_server_write_dkim_and_explains_the_socket() -> None:
    svc = service_section(SERVER_UNIT)
    writable = svc["ReadWritePaths"].split()
    assert "/etc/pyexchangeserver/dkim" in writable
    text = SERVER_UNIT.read_text(encoding="utf-8")
    assert "pyx-admin-helper.sock" in text and "dkim" in text
    assert "pyx-admin-helper" not in svc.get("InaccessiblePaths", "")
    # the backup credentials stay out of the server's reach: not writable, and root-only on disk
    assert not any(is_under("/etc/pyexchangeserver/backup", p) for p in writable)


def test_install_lays_out_the_helper_and_starts_nothing(tmp_path: Path) -> None:
    dest = tmp_path / "root"
    done = run_install(dest, "--litestream-bin", str(fake_litestream(tmp_path / "ls")))
    assert done.returncode == 0, done.stderr
    helper_path = dest / "usr/local/lib/pyx-ops/pyx_admin_helper.py"
    assert helper_path.stat().st_mode & 0o777 == 0o755
    assert helper_path.read_bytes() == SCRIPT.read_bytes()
    for unit in ("pyx-admin-helper.socket", "pyx-admin-helper.service"):
        assert (dest / "etc/systemd/system" / unit).read_bytes() == (OPS / unit).read_bytes()
    assert (dest / "var/lib/pyx-admin-helper").stat().st_mode & 0o777 == 0o700
    assert (dest / "etc/rspamd-docker").is_dir()
    assert "Installed, nothing started" in done.stdout and "pyx-admin-helper.socket" in done.stdout
    assert not (dest / "etc/systemd/system/sockets.target.wants").exists()
    # idempotent
    again = run_install(dest, "--litestream-bin", str(fake_litestream(tmp_path / "ls")))
    assert again.returncode == 0
    assert helper_path.read_bytes() == SCRIPT.read_bytes()


def test_install_dry_run_lists_the_helper_and_writes_nothing(tmp_path: Path) -> None:
    dest = tmp_path / "root"
    done = run_install(dest, "--dry-run", "--litestream-bin", str(fake_litestream(tmp_path / "ls")))
    assert (
        done.returncode == 0
        and "pyx_admin_helper.py" in done.stdout
        and "pyx-admin-helper.socket" in done.stdout
    )
    assert not dest.exists()


def test_install_with_enable_in_a_destdir_still_starts_nothing(tmp_path: Path) -> None:
    done = run_install(
        tmp_path / "root", "--enable", "--litestream-bin", str(fake_litestream(tmp_path / "ls"))
    )
    assert done.returncode == 0 and "enabled:" not in done.stdout


def test_install_refuses_an_incomplete_tree_without_the_helper(tmp_path: Path) -> None:
    tree = tmp_path / "tree"
    shutil.copytree(OPS, tree, ignore=shutil.ignore_patterns("__pycache__"))
    (tree / "pyx_admin_helper.py").unlink()
    done = subprocess.run(
        [
            "bash",
            str(tree / "install.sh"),
            "--destdir",
            str(tmp_path / "d"),
            "--litestream-bin",
            str(fake_litestream(tmp_path / "ls")),
        ],
        capture_output=True,
        text=True,
    )
    assert done.returncode != 0 and "pyx_admin_helper.py is missing" in done.stderr


needs_analyze = pytest.mark.skipif(
    shutil.which("systemd-analyze") is None, reason="no systemd-analyze"
)


@needs_analyze
def test_systemd_accepts_both_units(tmp_path: Path) -> None:
    from .test_ops_unit_sandbox import runnable_copy, verify_complaints

    assert verify_complaints(runnable_copy(OPS / "pyx-admin-helper.service", tmp_path)) == []
    sock = tmp_path / "pyx-admin-helper.socket"
    sock.write_text((OPS / "pyx-admin-helper.socket").read_text(encoding="utf-8"), encoding="utf-8")
    assert verify_complaints(sock) == []
