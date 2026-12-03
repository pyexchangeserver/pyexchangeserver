"""Boot-and-probe smoke test for the Windows CI gate (cross-platform by construction).

Phase-4 Interop-suite runs co-locate the .NET test suites and this server on a
single ``windows-latest`` runner talking over loopback. This script de-risks
that setup: it provisions a throwaway SQLite database, TLS certificate, and
test user, boots the real server as a subprocess, and probes every listener
over loopback — the EAS OPTIONS handshake, a POX Autodiscover round trip, an
EWS GetFolder round trip, and the SMTP banner. It runs unchanged on
macOS/Linux for local validation and needs no external network.

The certificate is minted with ``trustme`` (pure Python, dev dependency)
rather than ``openssl``/``New-SelfSignedCertificate`` so certificate
generation behaves identically on every platform, and probes verify TLS
against the trustme CA instead of disabling verification.

Usage: ``uv run python scripts/windows_smoke.py``
"""

from __future__ import annotations

import base64
import os
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from email.message import Message
from pathlib import Path

import trustme

HTTP_HOST = "127.0.0.1"
HTTP_PORT = 8443
SMTP_HOST = "127.0.0.1"
SMTP_PORT = 8025
BASE_URL = f"https://localhost:{HTTP_PORT}"

USER_ADDRESS = "alice@example.com"
USER_PASSWORD = "smoke-Passw0rd"

BOOT_TIMEOUT = 30.0
PROBE_TIMEOUT = 10.0
SHUTDOWN_TIMEOUT = 10.0

MOBILESYNC_RESPONSE_SCHEMA = (
    "http://schemas.microsoft.com/exchange/autodiscover/mobilesync/responseschema/2006"
)
MOBILESYNC_REQUEST_NS = (
    "http://schemas.microsoft.com/exchange/autodiscover/mobilesync/requestschema/2006"
)
AUTODISCOVER_REQUEST = (
    '<?xml version="1.0" encoding="utf-8"?>'
    f'<Autodiscover xmlns="{MOBILESYNC_REQUEST_NS}"><Request>'
    f"<EMailAddress>{USER_ADDRESS}</EMailAddress>"
    f"<AcceptableResponseSchema>{MOBILESYNC_RESPONSE_SCHEMA}</AcceptableResponseSchema>"
    "</Request></Autodiscover>"
).encode()

GETFOLDER_REQUEST = (
    b'<?xml version="1.0" encoding="utf-8"?>'
    b'<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/"'
    b' xmlns:m="http://schemas.microsoft.com/exchange/services/2006/messages"'
    b' xmlns:t="http://schemas.microsoft.com/exchange/services/2006/types">'
    b'<soap:Header><t:RequestServerVersion Version="Exchange2013_SP1"/></soap:Header>'
    b"<soap:Body><m:GetFolder>"
    b"<m:FolderShape><t:BaseShape>Default</t:BaseShape></m:FolderShape>"
    b'<m:FolderIds><t:DistinguishedFolderId Id="inbox"/></m:FolderIds>'
    b"</m:GetFolder></soap:Body></soap:Envelope>"
)


class SmokeError(Exception):
    """Fatal harness failure — the server never became probeable."""


class ProbeError(Exception):
    """One probe's expectation was not met."""


# --------------------------------------------------------------------------- #
# Environment setup
# --------------------------------------------------------------------------- #


def _command(script: str, module: str) -> list[str]:
    """Resolve a console script, falling back to ``python -m`` if not on PATH.

    ``shutil.which`` honors PATHEXT, so on Windows this finds the ``.exe``
    shims uv installs into the venv's Scripts directory; the ``-m`` fallback
    covers running outside an activated environment.
    """
    exe = shutil.which(script)
    return [exe] if exe else [sys.executable, "-m", module]


def _write_certificates(work: Path) -> tuple[Path, Path, Path]:
    """Mint a throwaway CA + leaf certificate; return (ca, cert, key) paths."""
    ca = trustme.CA()
    leaf = ca.issue_cert("localhost", HTTP_HOST)
    ca_pem, cert_pem, key_pem = work / "ca.pem", work / "cert.pem", work / "key.pem"
    ca.cert_pem.write_to_path(str(ca_pem))
    with cert_pem.open("wb") as handle:
        for blob in leaf.cert_chain_pems:
            handle.write(blob.bytes())
    leaf.private_key_pem.write_to_path(str(key_pem))
    return ca_pem, cert_pem, key_pem


def _server_env(database_url: str, cert_pem: Path, key_pem: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYEXCHANGE_")}
    env.update(
        {
            "PYEXCHANGE_DATABASE_URL": database_url,
            "PYEXCHANGE_HTTP_HOST": HTTP_HOST,
            "PYEXCHANGE_HTTP_PORT": str(HTTP_PORT),
            "PYEXCHANGE_TLS_CERT": str(cert_pem),
            "PYEXCHANGE_TLS_KEY": str(key_pem),
            "PYEXCHANGE_SMTP_HOST": SMTP_HOST,
            "PYEXCHANGE_SMTP_PORT": str(SMTP_PORT),
            # Keep the server log current even if the process is killed hard.
            "PYTHONUNBUFFERED": "1",
        }
    )
    return env


def _provision_user(env: dict[str, str]) -> None:
    command = [
        *_command("pyexchange-admin", "pyexchangeserver.admin.cli"),
        "add-user",
        USER_ADDRESS,
        "--password",
        USER_PASSWORD,
        "--display-name",
        "Alice",
    ]
    result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=120)
    if result.returncode != 0:
        raise SmokeError(
            f"pyexchange-admin add-user failed ({result.returncode}):\n"
            f"{result.stdout}{result.stderr}"
        )
    print(f"provisioned {USER_ADDRESS}")


# --------------------------------------------------------------------------- #
# Server lifecycle
# --------------------------------------------------------------------------- #


def _read_log(log_path: Path) -> str:
    try:
        return log_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return f"(server log unreadable: {exc})"


def _wait_for_tls(server: subprocess.Popen[bytes], ctx: ssl.SSLContext, log_path: Path) -> None:
    """Poll until the HTTPS port completes a TLS handshake (or the server dies)."""
    deadline = time.monotonic() + BOOT_TIMEOUT
    while time.monotonic() < deadline:
        if server.poll() is not None:
            raise SmokeError(
                f"server exited early (code {server.returncode}); log:\n{_read_log(log_path)}"
            )
        try:
            with (
                socket.create_connection((HTTP_HOST, HTTP_PORT), timeout=2.0) as sock,
                ctx.wrap_socket(sock, server_hostname="localhost"),
            ):
                return
        except OSError:
            time.sleep(0.5)
    raise SmokeError(
        f"no TLS accept on {HTTP_HOST}:{HTTP_PORT} within {BOOT_TIMEOUT:.0f}s; "
        f"log:\n{_read_log(log_path)}"
    )


def _terminate(server: subprocess.Popen[bytes]) -> None:
    if server.poll() is not None:
        return
    server.terminate()
    try:
        server.wait(timeout=SHUTDOWN_TIMEOUT)
    except subprocess.TimeoutExpired:
        server.kill()
        server.wait(timeout=SHUTDOWN_TIMEOUT)


# --------------------------------------------------------------------------- #
# Probes
# --------------------------------------------------------------------------- #


def _request(
    ctx: ssl.SSLContext,
    url: str,
    *,
    method: str,
    body: bytes | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, Message, bytes]:
    request = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
    opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=ctx))
    try:
        with opener.open(request, timeout=PROBE_TIMEOUT) as response:
            return response.status, response.headers, response.read()
    except urllib.error.HTTPError as exc:
        payload = exc.read()
        exc.close()
        return exc.code, exc.headers, payload


def _basic_auth() -> str:
    token = base64.b64encode(f"{USER_ADDRESS}:{USER_PASSWORD}".encode()).decode("ascii")
    return f"Basic {token}"


def probe_eas_options(ctx: ssl.SSLContext) -> str:
    url = f"{BASE_URL}/Microsoft-Server-ActiveSync"
    status, headers, _body = _request(ctx, url, method="OPTIONS")
    if status != 200:
        raise ProbeError(f"expected HTTP 200, got {status}")
    missing = [k for k in ("MS-Server-ActiveSync", "MS-ASProtocolVersions") if not headers.get(k)]
    if missing:
        raise ProbeError(f"missing headers: {', '.join(missing)}")
    return f"HTTP 200, MS-ASProtocolVersions={headers['MS-ASProtocolVersions']}"


def probe_autodiscover(ctx: ssl.SSLContext) -> str:
    url = f"{BASE_URL}/autodiscover/autodiscover.xml"
    status, headers, body = _request(
        ctx,
        url,
        method="POST",
        body=AUTODISCOVER_REQUEST,
        headers={"Authorization": _basic_auth(), "Content-Type": "text/xml"},
    )
    if status != 200:
        raise ProbeError(f"expected HTTP 200, got {status}")
    content_type = headers.get("Content-Type", "")
    if not content_type.startswith("text/xml"):
        raise ProbeError(f"expected text/xml, got {content_type!r}")
    if b"<Type>MobileSync</Type>" not in body:
        raise ProbeError("response lacks a MobileSync server block")
    return "HTTP 200 text/xml with a MobileSync settings block"


def probe_ews_getfolder(ctx: ssl.SSLContext) -> str:
    url = f"{BASE_URL}/EWS/Exchange.asmx"
    status, _headers, body = _request(
        ctx,
        url,
        method="POST",
        body=GETFOLDER_REQUEST,
        headers={"Authorization": _basic_auth(), "Content-Type": "text/xml"},
    )
    if status != 200:
        raise ProbeError(f"expected HTTP 200, got {status}")
    if b"GetFolderResponseMessage" not in body:
        raise ProbeError(f"response is not a GetFolderResponse: {body[:200]!r}")
    if b"<m:ResponseCode>NoError</m:ResponseCode>" not in body:
        raise ProbeError(f"GetFolder did not return NoError: {body[:200]!r}")
    return "HTTP 200, GetFolder(inbox) ResponseCode NoError"


def probe_smtp_banner() -> str:
    with socket.create_connection((SMTP_HOST, SMTP_PORT), timeout=PROBE_TIMEOUT) as sock:
        sock.settimeout(PROBE_TIMEOUT)
        banner = sock.recv(512)
    if not banner.startswith(b"220"):
        raise ProbeError(f"expected a 220 banner, got {banner!r}")
    return f"connected, {banner.decode('ascii', 'replace').strip()}"


def _run_probes(ctx: ssl.SSLContext) -> bool:
    probes: list[tuple[str, Callable[[], str]]] = [
        ("EAS OPTIONS", lambda: probe_eas_options(ctx)),
        ("Autodiscover POST", lambda: probe_autodiscover(ctx)),
        ("EWS GetFolder", lambda: probe_ews_getfolder(ctx)),
        ("SMTP banner", probe_smtp_banner),
    ]
    ok = True
    for name, probe in probes:
        try:
            detail = probe()
        except Exception as exc:  # noqa: BLE001 - report every probe, then fail
            print(f"FAIL  {name}: {exc}")
            ok = False
        else:
            print(f"PASS  {name}: {detail}")
    return ok


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #


def _run(work: Path) -> bool:
    ca_pem, cert_pem, key_pem = _write_certificates(work)
    db_path = work / "smoke.db"
    env = _server_env(f"sqlite+pysqlite:///{db_path.as_posix()}", cert_pem, key_pem)
    _provision_user(env)

    ctx = ssl.create_default_context(cafile=str(ca_pem))
    log_path = work / "server.log"
    with log_path.open("wb") as log:
        server = subprocess.Popen(
            _command("pyexchange", "pyexchangeserver"),
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
    try:
        _wait_for_tls(server, ctx, log_path)
        print(f"server is up on {BASE_URL} (pid {server.pid})")
        ok = _run_probes(ctx)
    finally:
        _terminate(server)
    if not ok:
        print(f"--- server log ---\n{_read_log(log_path)}")
    return ok


def main() -> int:
    print(f"windows_smoke: platform={sys.platform}, python={sys.version.split()[0]}")
    try:
        # ignore_cleanup_errors: on Windows the SQLite file can outlive a hard
        # kill of the server by a beat; a leaked temp dir must not fail CI.
        with tempfile.TemporaryDirectory(
            prefix="pyexchange-smoke-", ignore_cleanup_errors=True
        ) as tmp:
            ok = _run(Path(tmp))
    except SmokeError as exc:
        print(f"FATAL: {exc}")
        ok = False
    print(f"SMOKE {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
