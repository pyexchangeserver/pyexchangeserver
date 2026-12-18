"""Run the measuring matrix: for each (scenario, size), a fresh scratch database, sink, server and
lock probe; the client; then everything stopped. Not product code.

``python run.py <out dir> <scenario>:<MiB>[,<MiB>...] ...``

Every process runs in its own memory-capped scope (the server: 2500M, no swap, so a send that
needs more is killed in its scope and recorded, never the session or the box).
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import trustme
from common import (
    HERE,
    HTTP_PORT,
    LOOPBACK,
    MSA_PORT,
    PYTHON,
    SINK_PORT,
    SMTP_PORT,
    SMTPS_PORT,
    WEB_PORT,
    Paths,
)
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

SERVER_CAP = os.environ.get("SEND1_SERVER_CAP", "2500M")
#: With "1536M" (and SEND1_SERVER_CAP=2G, SEND1_SERVER_SWAP=512M) the server runs under the live
#: unit's caps.
SERVER_HIGH = os.environ.get("SEND1_SERVER_HIGH", "")
SERVER_SWAP = os.environ.get("SEND1_SERVER_SWAP", "0")
#: MALLOC_MMAP_THRESHOLD_ for the server under measure, in bytes; empty: glibc's default, as the
#: service runs (the allocator is trimmed when a large send ends, in place of a setting).
#: 131072 was measured.
SERVER_MALLOC = os.environ.get("SEND1_SERVER_MALLOC", "")


def scoped(cap: str, swap: str, command: list[str], high: str = "", **kwargs) -> subprocess.Popen:  # noqa: ANN003
    extra = ["-p", f"MemoryHigh={high}"] if high else []
    return subprocess.Popen(
        [
            "systemd-run",
            "--user",
            "--scope",
            "--quiet",
            "-p",
            f"MemoryMax={cap}",
            "-p",
            f"MemorySwapMax={swap}",
            *extra,
            "--",
            *command,
        ],
        **kwargs,
    )


def wait_port(port: int, process: subprocess.Popen, timeout: float = 60.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            return False
        try:
            with socket.create_connection((LOOPBACK, port), timeout=0.5):
                return True
        except OSError:
            time.sleep(0.2)
    return False


def stop(process: subprocess.Popen | None, timeout: float = 30.0) -> int | None:
    if process is None:
        return None
    if process.poll() is None:
        process.send_signal(signal.SIGTERM)
        try:
            process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
    return process.returncode


def prepare(root: Path) -> Paths:
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True)
    paths = Paths(root)
    ca = trustme.CA()
    ca.cert_pem.write_to_path(str(paths.ca))
    leaf = ca.issue_cert(LOOPBACK, "localhost")
    leaf.private_key_pem.write_to_path(str(paths.key))
    leaf.cert_chain_pems[0].write_to_path(str(paths.cert))
    with open(paths.cert, "ab") as chain:
        for pem in leaf.cert_chain_pems[1:]:
            chain.write(pem.bytes())
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    paths.dkim_key.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    return paths


def server_environment(paths: Paths) -> dict[str, str]:
    return {
        "PATH": "/usr/bin:/bin",
        "HOME": str(paths.root),
        "LANG": "C.UTF-8",
        "PYTHONUNBUFFERED": "1",
        "SSL_CERT_FILE": str(paths.ca),
        "SEND1_PROBE_OUT": str(paths.events),
        "PYEXCHANGE_DATABASE_URL": f"sqlite+pysqlite:///{paths.db}",
        "PYEXCHANGE_HTTP_HOST": LOOPBACK,
        "PYEXCHANGE_HTTP_PORT": str(HTTP_PORT),
        "PYEXCHANGE_SMTP_HOST": LOOPBACK,
        "PYEXCHANGE_SMTP_PORT": str(SMTP_PORT),
        "PYEXCHANGE_SMTP_MX_AUTH": "1",  # the scanner scenario submits on the MX port
        "PYEXCHANGE_MSA_HOST": LOOPBACK,
        "PYEXCHANGE_MSA_SUBMISSION_PORT": str(MSA_PORT),
        "PYEXCHANGE_MSA_SMTPS_PORT": str(SMTPS_PORT),
        "PYEXCHANGE_SMARTHOST": f"{LOOPBACK}:{SINK_PORT}",
        "PYEXCHANGE_HELO_NAME": "mx.example.invalid",
        "PYEXCHANGE_TLS_CERT": str(paths.cert),
        "PYEXCHANGE_TLS_KEY": str(paths.key),
        "PYEXCHANGE_DKIM_DOMAIN": "example.invalid",
        "PYEXCHANGE_DKIM_SELECTOR": "s1",
        "PYEXCHANGE_DKIM_KEY_PATH": str(paths.dkim_key),
        "PYEXCHANGE_SRS_SECRET": secrets.token_hex(16),
        "PYEXCHANGE_SRS_DOMAIN": "example.invalid",
        "PYEXCHANGE_INBOUND_AUTH": "1",
        "PYEXCHANGE_INBOUND_AUTHSERV_ID": "mx.example.invalid",
        "PYEXCHANGE_RSPAMD_URL": "",
        "PYEXCHANGE_LOG_LEVEL": "INFO",
        "PYEXCHANGE_WEB_PORT": str(WEB_PORT),
        "PYEXCHANGE_WEB_HOST": LOOPBACK,
        "PYEXCHANGE_WEB_ORIGIN": f"https://{LOOPBACK}:{WEB_PORT}",
        "PYEXCHANGE_WEB_DEV": "1",
        **({"MALLOC_MMAP_THRESHOLD_": SERVER_MALLOC} if SERVER_MALLOC else {}),
        # The probe's own switches (server_probe.py), such as SEND1_PROBE_BLOBIO=0.
        **{
            k: v
            for k, v in os.environ.items()
            if k.startswith("SEND1_PROBE_") and k != "SEND1_PROBE_OUT"
        },
    }


def one(out: Path, scenario: str, attach_mib: float) -> dict:
    root = out / f"{scenario}-{attach_mib:g}"
    paths = prepare(root)
    record: dict = {"scenario": scenario, "attach_mib": attach_mib, "root": str(root)}
    plain_env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(root),
        "LANG": "C.UTF-8",
        "PYTHONPATH": str(HERE),
    }
    seeded = subprocess.run(
        [
            "systemd-run",
            "--user",
            "--scope",
            "--quiet",
            "-p",
            "MemoryMax=2500M",
            "-p",
            "MemorySwapMax=0",
            "--",
            "/usr/bin/env",
            "-i",
            *[f"{k}={v}" for k, v in plain_env.items()],
            PYTHON,
            str(HERE / "seed.py"),
            str(paths.db),
            scenario,
            str(attach_mib),
        ],
        capture_output=True,
        text=True,
        cwd=HERE,
    )
    if seeded.returncode != 0:
        record["error"] = f"seed failed: {seeded.stderr[-2000:]}"
        return record
    sink = server = probe = None
    try:
        sink = scoped(
            "800M",
            "0",
            [
                PYTHON,
                str(HERE / "sink.py"),
                str(SINK_PORT),
                str(paths.cert),
                str(paths.key),
                str(paths.sink_log),
            ],
            cwd=HERE,
        )
        env = server_environment(paths)
        with open(paths.server_log, "wb") as log:
            server = scoped(
                SERVER_CAP,
                SERVER_SWAP,
                [
                    "/usr/bin/env",
                    "-i",
                    *[f"{k}={v}" for k, v in env.items()],
                    PYTHON,
                    str(HERE / "server_probe.py"),
                ],
                high=SERVER_HIGH,
                cwd=root,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
        for port in (SINK_PORT, HTTP_PORT, WEB_PORT, SMTP_PORT, MSA_PORT):
            if not wait_port(port, server if port != SINK_PORT else sink):
                record["error"] = f"port {port} did not come up"
                return record
        cmdline = Path(f"/proc/{server.pid}/cmdline").read_bytes()
        assert b"server_probe.py" in cmdline, cmdline
        time.sleep(2.0)
        probe = subprocess.Popen(
            [PYTHON, str(HERE / "lockprobe.py"), str(paths.db), str(paths.locks)], cwd=HERE
        )
        time.sleep(0.5)
        client = subprocess.run(
            [
                "systemd-run",
                "--user",
                "--scope",
                "--quiet",
                "-p",
                "MemoryMax=1500M",
                "-p",
                "MemorySwapMax=0",
                "--",
                "/usr/bin/env",
                "-i",
                *[f"{k}={v}" for k, v in plain_env.items()],
                PYTHON,
                str(HERE / "client.py"),
                scenario,
                str(attach_mib),
                str(root),
                str(server.pid),
            ],
            capture_output=True,
            text=True,
            cwd=HERE,
            timeout=1800,
        )
        record["client_rc"] = client.returncode
        record["client_out"] = client.stdout[-2000:]
        record["client_err"] = client.stderr[-3000:]
        record["server_alive"] = server.poll() is None
        # The scope's own peak (anon memory AND the page cache charged to it, e.g. the WAL it
        # wrote): what MemoryHigh / MemoryMax act on. One scope per run, so this is the run's
        # whole life.
        try:
            cgroup = (
                Path(f"/proc/{server.pid}/cgroup")
                .read_text(encoding="utf-8")
                .strip()
                .split("::", 1)[1]
            )
            base = Path("/sys/fs/cgroup") / cgroup.lstrip("/")
            record["cgroup_peak"] = int((base / "memory.peak").read_text(encoding="utf-8"))
            stat = dict(
                line.split()
                for line in (base / "memory.stat").read_text(encoding="utf-8").splitlines()
            )
            record["cgroup_file_now"] = int(stat.get("file", 0))
            record["cgroup_anon_now"] = int(stat.get("anon", 0))
        except (OSError, IndexError, ValueError) as exc:
            record["cgroup_error"] = repr(exc)
    finally:
        stop(probe, 10)
        record["server_rc"] = stop(server)
        stop(sink, 10)
        # The scratch database can be hundreds of MB and the disk is shared with the live service.
        for suffix in ("", "-wal", "-shm"):
            paths.db.with_name(paths.db.name + suffix).unlink(missing_ok=True)
    return record


def main() -> int:
    out = Path(sys.argv[1]).resolve()
    out.mkdir(parents=True, exist_ok=True)
    plan: list[tuple[str, float]] = []
    for spec in sys.argv[2:]:
        scenario, _, sizes = spec.partition(":")
        plan.extend((scenario, float(size)) for size in sizes.split(","))
    with open(out / "runs.jsonl", "a", encoding="utf-8") as runs:
        for scenario, size in plan:
            started = time.time()
            record = one(out, scenario, size)
            record["wall"] = round(time.time() - started, 1)
            runs.write(json.dumps(record) + "\n")
            runs.flush()
            print(
                json.dumps(
                    {
                        k: record.get(k)
                        for k in (
                            "scenario",
                            "attach_mib",
                            "client_rc",
                            "server_rc",
                            "error",
                            "server_alive",
                            "wall",
                        )
                    }
                ),
                flush=True,
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
