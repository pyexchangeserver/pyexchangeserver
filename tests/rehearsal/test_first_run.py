"""The first run, end to end, with REAL processes.

What is real: the ``pyexchange`` console script (``__main__`` in a subprocess), setup mode and its
two listeners, the wizard driven over HTTPS, the DKIM key, the RFC 8555 exchange with
``tests/adminops/fake_acme.py`` running as its own process (HTTP-01 fetched from the server's real
port-80 listener), the certificate that exchange issued, direct mode (``serve_direct``: one TLS
listener answering webmail and EAS by Host), the web sign-in with two-step, the admin elevation,
SMTP with STARTTLS verified against the issued chain, a delivery into the Inbox, and the exit
status of both runs.

What is faked: the DNS answers (a table file read by ``setup/testhooks.py``), the port-25
reachability and public-IP lookups of the preflight (same file), the ACME CA (a test CA), and the
names (``*.example.test`` resolve to 127.0.0.1 in the test's HTTP client). Everything binds
loopback on high ports (the ``DIRECT_*`` ports overridden). Nothing touches the helper socket,
systemd or /etc.

Run: ``PYX_REHEARSAL=1 uv run pytest tests/rehearsal``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import smtplib
import socket
import sqlite3
import ssl
import subprocess
import sys
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import aiohttp
import pytest
from aiohttp.abc import AbstractResolver

from pyexchangeserver.web.core import totp

pytestmark = pytest.mark.rehearsal

HERE = Path(__file__).resolve().parent
BIN = Path(sys.executable).parent
DOMAIN = "example.test"
MAIL_HOST = f"mail.{DOMAIN}"
WEBMAIL_HOST = f"webmail.{DOMAIN}"
ADDRESS = f"admin@{DOMAIN}"
PASSWORD = "rehearsal passphrase of many words"
CSRF_META = re.compile(r'name="csrf-token" content="([^"]+)"')
CSRF_INPUT = re.compile(r'name="csrf_token" value="([^"]+)"')


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def wait_port(port: int, seconds: float = 40) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        with socket.socket() as s:
            s.settimeout(0.5)
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return
        time.sleep(0.2)
    raise AssertionError(f"nothing listened on {port}")


def port_closed(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) != 0


class Loopback(AbstractResolver):
    """Every name is this machine (the stand-in for the DNS records the owner would publish)."""

    async def resolve(self, host: str, port: int = 0, family: int = socket.AF_INET) -> list[Any]:
        return [
            {
                "hostname": host,
                "host": "127.0.0.1",
                "port": port,
                "family": socket.AF_INET,
                "proto": 0,
                "flags": 0,
            }
        ]

    async def close(self) -> None:
        return None


class Rig:
    def __init__(self, root: Path) -> None:
        self.root = root
        (root / "state").mkdir()
        self.ports = {
            name: free_port()
            for name in ("setup", "http", "https", "eas", "smtp", "submission", "smtps", "acme")
        }
        self.db = root / "pyexchange.db"
        self.hooks = root / "hooks.json"
        self.ca = root / "fake-ca.pem"
        self.procs: list[subprocess.Popen[bytes]] = []

    def env(self, *, setup_hooks: bool) -> dict[str, str]:
        p = self.ports
        env = {
            "PATH": f"{BIN}:/usr/bin:/bin",
            "HOME": str(self.root),
            "PYEXCHANGE_DATABASE_URL": f"sqlite+pysqlite:///{self.db}",
            "PYEXCHANGE_STATE_DIR": str(self.root / "state"),
            "PYEXCHANGE_DKIM_DIR": str(self.root / "dkim"),
            "PYEXCHANGE_SETUP_PORT": str(p["setup"]),
            "PYEXCHANGE_HTTP_HOST": "127.0.0.1",
            "PYEXCHANGE_HTTP_PORT": str(p["eas"]),
            "PYEXCHANGE_DIRECT_HTTPS_PORT": str(p["https"]),
            "PYEXCHANGE_DIRECT_HTTP_PORT": str(p["http"]),
            "PYEXCHANGE_SMTP_HOST": "127.0.0.1",
            "PYEXCHANGE_SMTP_PORT": str(p["smtp"]),
            "PYEXCHANGE_MSA_HOST": "127.0.0.1",
            "PYEXCHANGE_MSA_SUBMISSION_PORT": str(p["submission"]),
            "PYEXCHANGE_MSA_SMTPS_PORT": str(p["smtps"]),
            "PYEXCHANGE_LOG_LEVEL": "INFO",
        }
        if setup_hooks:
            env["PYEXCHANGE_WEB_DEV"] = "1"
            env["PYEXCHANGE_SETUP_TEST_HOOKS"] = str(self.hooks)
        return env

    def start(self, argv: list[str], log: str, env: dict[str, str]) -> subprocess.Popen[bytes]:
        proc = subprocess.Popen(  # noqa: S603 - fixed argument lists, scratch paths
            argv,
            env=env,
            stdout=open(self.root / f"{log}.out", "wb"),  # noqa: SIM115
            stderr=open(self.root / f"{log}.err", "wb"),  # noqa: SIM115
            cwd=self.root,
        )
        self.procs.append(proc)
        return proc

    def log(self, name: str) -> str:
        parts = [self.root / f"{name}.out", self.root / f"{name}.err"]
        return "\n".join(
            p.read_text(errors="replace", encoding="utf-8") for p in parts if p.exists()
        )

    def stop_all(self) -> None:
        for proc in self.procs:
            if proc.poll() is None:
                proc.terminate()
        for proc in self.procs:
            try:
                proc.wait(10)
            except subprocess.TimeoutExpired:
                proc.kill()


@pytest.fixture
def rig(tmp_path: Path) -> Iterator[Rig]:
    r = Rig(tmp_path)
    try:
        yield r
    finally:
        r.stop_all()


class Page:
    def __init__(self, status: int, headers: Any, text: str) -> None:
        self.status, self.headers, self.text = status, headers, text


class Client:
    """A browser-ish HTTPS client: cookies, redirects off, CSRF remembered per page."""

    def __init__(
        self, base: str, origin: str, ssl_context: ssl.SSLContext | bool, host: str = ""
    ) -> None:
        self.base, self.origin, self.csrf, self.host = base, origin, "", host
        jar = aiohttp.CookieJar(unsafe=True)
        connector = aiohttp.TCPConnector(ssl=ssl_context, resolver=Loopback())
        self.http = aiohttp.ClientSession(connector=connector, cookie_jar=jar)

    async def get(self, path: str, **kw: Any) -> Page:
        async with self.http.get(self.base + path, allow_redirects=False, **kw) as resp:
            text = await resp.text()
            found = CSRF_META.search(text) or CSRF_INPUT.search(text)
            if found:
                self.csrf = found.group(1)
            return Page(resp.status, resp.headers, text)

    async def post(
        self, path: str, data: dict[str, str] | None = None, *, csrf: bool = True
    ) -> Page:
        form = dict(data or {})
        if csrf:
            form["csrf_token"] = self.csrf
        async with self.http.post(
            self.base + path, data=form, headers={"Origin": self.origin}, allow_redirects=False
        ) as resp:
            return Page(resp.status, resp.headers, await resp.text())

    async def close(self) -> None:
        await self.http.close()


def expect(page: Page, status: int, what: str) -> None:
    assert page.status == status, f"{what}: {page.status} (wanted {status}): {page.text[:600]}"


async def wizard_until_two_step(rig: Rig, token: str, used: dict[str, Any]) -> None:
    """Token, preflight, domain, DNS, TLS, the account and the two-step code; then the process
    is killed (the crash of g3d) before the recovery codes are acknowledged."""
    port = rig.ports["setup"]
    base = f"https://127.0.0.1:{port}"
    insecure = ssl.create_default_context()
    insecure.check_hostname, insecure.verify_mode = False, ssl.CERT_NONE
    c = Client(base, base, insecure)
    try:
        # the page before the token has a token form and nothing else
        first = await c.get("/")
        assert first.status == 200 and 'name="token"' in first.text
        denied = await c.get("/step/domain")
        assert 'name="token"' in denied.text or denied.status in (303, 401, 403, 404)
        expect(await c.post("/token", {"token": token}, csrf=False), 303, "token")
        await c.get("/")
        # 1. preflight
        await c.get("/step/preflight")
        run = await c.get("/step/preflight/run")
        expect(run, 200, "preflight run")
        expect(await c.post("/step/preflight"), 303, "preflight done")
        # 2. domain
        await c.get("/step/domain")
        expect(
            await c.post(
                "/step/domain",
                {
                    "domain": DOMAIN,
                    "mail_host": "",
                    "webmail_host": "",
                    "ipv4": "203.0.113.10",
                    "ipv6": "",
                    "selector": "mail",
                },
            ),
            303,
            "domain",
        )
        # 3. DNS: publish some records through the table, read the matrix
        rig.hooks.write_text(
            json.dumps(
                {
                    **json.loads(rig.hooks.read_text(encoding="utf-8")),
                    "dns": {
                        f"{MAIL_HOST}|A": ["203.0.113.10"],
                        f"{WEBMAIL_HOST}|A": ["203.0.113.10"],
                    },
                }
            ),
            encoding="utf-8",
        )
        await c.get("/step/dns")
        matrix = await c.get("/step/dns/matrix")
        expect(matrix, 200, "dns matrix")
        assert "203.0.113.10" in matrix.text
        zone = await c.get("/step/dns/zone")
        expect(zone, 200, "zone file")
        assert f"mail._domainkey.{DOMAIN}" in zone.text
        expect(await c.post("/step/dns"), 303, "dns done")
        # 4. TLS from the fake ACME process, validated over the real port-80 listener
        await c.get("/step/tls")
        expect(
            await c.post("/step/tls", {"mode": "letsencrypt", "email": ADDRESS}), 200, "tls start"
        )
        for _ in range(120):
            status = await c.get("/step/tls/status")
            if 'name="csrf_token"' in status.text and "/step/tls/done" in status.text:
                break
            assert "error" not in status.text.lower() or "Nothing is running" in status.text, (
                status.text[:800]
            )
            await asyncio.sleep(0.5)
        else:
            raise AssertionError("the certificate was never issued: " + status.text[:800])
        expect(await c.post("/step/tls/done"), 303, "tls done")
        # 5. the account
        await c.get("/step/account")
        expect(
            await c.post(
                "/step/account",
                {
                    "local": "admin",
                    "password": PASSWORD,
                    "confirm": PASSWORD,
                    "display_name": "Ann",
                },
            ),
            303,
            "account",
        )
        # 6. two-step
        page = await c.get("/step/twostep")
        secret = re.search(r'two-step-secret">([^<]+)<', page.text)
        assert secret, page.text[:800]
        secret_text = secret.group(1).replace(" ", "").replace("-", "")
        code = totp.code_for_step(secret_text, totp.step_at(datetime.now(UTC)))
        expect(await c.post("/step/twostep", {"code": code}), 303, "two-step code")
        used["secret"] = secret_text
        used["last"] = totp.step_at(datetime.now(UTC))
    finally:
        await c.close()


async def wizard_resume(rig: Rig, token: str, used: dict[str, Any]) -> None:
    """The restarted wizard: the account exists, so it asks for ITS password and code."""
    port = rig.ports["setup"]
    base = f"https://127.0.0.1:{port}"
    insecure = ssl.create_default_context()
    insecure.check_hostname, insecure.verify_mode = False, ssl.CERT_NONE
    c = Client(base, base, insecure)
    try:
        expect(await c.post("/token", {"token": token}, csrf=False), 303, "token (2nd run)")
        root = await c.get("/")
        assert root.status == 303 and root.headers["Location"] == "/step/twostep"
        # two-step is already on (its recovery codes were lost in the crash): no second enrolment
        step = await c.get("/step/twostep")
        assert step.status == 303 and step.headers["Location"] == "/step/account"
        page = await c.get("/step/account")
        assert "Continue with your account" in page.text and ADDRESS in page.text
        assert 'name="confirm"' not in page.text  # no second account is offered
        wrong = await c.post("/step/account/resume", {"password": "not it", "code": "000000"})
        assert wrong.status == 400
        code = await fresh_code(used)
        expect(
            await c.post("/step/account/resume", {"password": PASSWORD, "code": code}),
            303,
            "resume",
        )
        # 7. components (none), then finish
        expect(await c.post("/step/components"), 303, "components done")
        fin = await c.get("/step/finish")
        expect(fin, 200, "finish page")
        assert "Not done yet" not in fin.text
        expect(await c.post("/finish"), 200, "finish")
        gone = await c.get("/step/finish")
        assert gone.status == 404
    finally:
        await c.close()


async def fresh_code(used: dict[str, Any]) -> str:
    """A code the server has not seen: its step is after the last one used and inside the window."""
    while True:
        now = totp.step_at(datetime.now(UTC))
        if now + 1 > used["last"]:
            used["last"] = now + 1
            return totp.code_for_step(used["secret"], now + 1)
        await asyncio.sleep(1)


def fingerprint_of(port: int) -> str:
    pem = ssl.get_server_certificate(("127.0.0.1", port))
    digest = hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest().upper()
    return ":".join(digest[i : i + 2] for i in range(0, 64, 2))


def test_first_run_end_to_end(rig: Rig) -> None:
    asyncio.run(_rehearsal(rig))


async def _rehearsal(rig: Rig) -> None:
    p = rig.ports
    # ---- the fake ACME server, a real process
    acme = rig.start(
        [
            sys.executable,
            str(HERE / "fake_acme_process.py"),
            str(p["acme"]),
            f"http://127.0.0.1:{p['http']}",
            str(rig.ca),
        ],
        "acme",
        {"PATH": f"{BIN}:/usr/bin:/bin", "HOME": str(rig.root)},
    )
    wait_port(p["acme"])
    assert acme.poll() is None
    rig.hooks.write_text(
        json.dumps({"acme_directory": f"http://127.0.0.1:{p['acme']}/directory", "dns": {}}),
        encoding="utf-8",
    )
    # ---- setup mode: the real entry point
    entry = str(BIN / "pyexchange")
    setup = rig.start([entry], "setup", rig.env(setup_hooks=True))
    wait_port(p["setup"])
    log = rig.log("setup")
    token = re.search(r"Token:\s+(\S+)", log)
    assert token, log
    announced = re.search(r"SHA-256 ([0-9A-F:]{95})", log)
    assert announced and announced.group(1) == fingerprint_of(p["setup"])
    assert "TEST HOOKS ON" in log
    used: dict[str, Any] = {}
    await wizard_until_two_step(rig, token.group(1), used)
    # ---- the crash: the process dies after the account exists, before the wizard finished
    setup.kill()
    setup.wait(10)
    con = sqlite3.connect(f"file:{rig.db}?mode=ro", uri=True)
    mid = dict(con.execute("select key, value from server_setting"))
    users = con.execute("select count(*) from user").fetchone()[0]
    con.close()
    assert users == 1 and mid.get("setup_in_progress") == "1" and "setup_complete" not in mid
    # ---- started again as systemd would (Restart=always): setup mode resumes
    setup = rig.start([entry], "setup2", rig.env(setup_hooks=True))
    wait_port(p["setup"])
    log2 = rig.log("setup2")
    token2 = re.findall(r"Token:\s+(\S+)", log2)
    assert token2 and token2[-1] != token.group(1), log2
    await wizard_resume(rig, token2[-1], used)
    assert setup.wait(30) == 0, rig.log("setup2")[-2000:]
    assert port_closed(p["setup"])
    assert "setup: finished" in rig.log("setup2")
    # the database now carries what the wizard decided
    con = sqlite3.connect(f"file:{rig.db}?mode=ro", uri=True)
    settings = dict(con.execute("select key, value from server_setting"))
    con.close()
    assert settings["setup_complete"] == "1" and settings["DIRECT_TLS"] == "1"
    assert "setup_in_progress" not in settings and "setup_token" not in settings
    # ---- normal mode, as systemd starts it again
    server = rig.start([entry], "server", rig.env(setup_hooks=False))
    wait_port(p["https"])
    wait_port(p["smtp"])
    assert port_closed(p["setup"]), "the setup port must stay closed"
    context = ssl.create_default_context(cafile=str(rig.ca))  # the issued chain, verified
    web_c = Client(f"https://{WEBMAIL_HOST}:{p['https']}", f"https://{WEBMAIL_HOST}", context)
    mail_c = Client(f"https://{MAIL_HOST}:{p['https']}", f"https://{MAIL_HOST}", context)
    try:
        # one listener, two apps by Host
        root = await web_c.get("/")
        assert root.status in (200, 302, 303), (root.status, rig.log("server")[-1500:])
        sign = await web_c.get("/signin")
        expect(sign, 200, "web sign-in page")
        assert "Sign in" in sign.text
        eas = await mail_c.get("/Microsoft-Server-ActiveSync")
        assert eas.status in (401, 405), (eas.status, eas.text[:300])  # the protocol app (GET: 405)
        options = await mail_c.http.options(
            f"{mail_c.base}/Microsoft-Server-ActiveSync",
            headers={"Authorization": aiohttp.encode_basic_auth(ADDRESS, PASSWORD)},
        )
        assert options.status == 200 and "MS-Server-ActiveSync" in options.headers, options.headers
        # the web UI is not on the mail host and the setup routes are gone from both
        assert (await mail_c.get("/signin")).status != 200
        for client in (web_c, mail_c):
            for path in ("/step/preflight", "/token", "/finish"):
                assert (await client.get(path)).status in (404, 405, 401), path
        # sign in with two-step (the codes are fresh ones: the server refuses a step it has seen)
        await web_c.get("/signin")
        r = await web_c.post("/signin", {"username": ADDRESS, "password": PASSWORD})
        assert r.status == 303, (r.status, r.text[:500])
        r = await web_c.post("/signin/code", {"code": await fresh_code(used)})
        assert r.status == 303, (r.status, r.text[:500])
        # /admin needs the elevation (password + a second code: a recovery code)
        adm = await web_c.get("/admin")
        assert adm.status == 303 and "/admin/elevate" in adm.headers["Location"], adm.status
        await web_c.get("/admin/elevate")
        r = await web_c.post(
            "/admin/elevate",
            {"password": PASSWORD, "code": await fresh_code(used), "next": "/admin"},
        )
        assert r.status == 303, (r.status, r.text[:500])
        dash = await web_c.get("/admin")
        expect(dash, 200, "admin dashboard")
        # ---- SMTP: STARTTLS with the issued certificate, a delivery to the Inbox
        msg = EmailMessage()
        msg["From"] = "friend@elsewhere.example"
        msg["To"] = ADDRESS
        msg["Subject"] = "rehearsal hello"
        msg["Message-ID"] = "<rehearsal-1@elsewhere.example>"
        msg["Date"] = "Fri, 06 Nov 2026 12:00:00 +0000"
        msg.set_content("It arrived through the real listener.")

        def deliver() -> dict[str, tuple[int, bytes]]:
            with smtplib.SMTP("127.0.0.1", p["smtp"], timeout=20) as smtp:
                smtp.ehlo("client.example")
                assert smtp.has_extn("starttls")
                smtp.starttls(context=context)  # server_hostname below via the context check
                smtp.ehlo("client.example")
                return smtp.send_message(msg)

        # verify the name as a client would
        context_named = ssl.create_default_context(cafile=str(rig.ca))
        with smtplib.SMTP("127.0.0.1", p["smtp"], timeout=20) as probe:
            probe.ehlo("client.example")
            code_, _ = probe.docmd("STARTTLS")
            assert code_ == 220
            assert probe.sock is not None
            tls = context_named.wrap_socket(probe.sock, server_hostname=MAIL_HOST)
            names = tls.getpeercert()
            assert names is not None and ("DNS", MAIL_HOST) in tuple(
                names.get("subjectAltName", ())
            )  # type: ignore[arg-type]
            tls.close()
        # (the connection above is spent; the delivery uses a fresh one with hostname checking off,
        # the name having been verified)
        context.check_hostname = False
        refused = await asyncio.to_thread(deliver)
        assert refused == {}, refused
        deadline = time.monotonic() + 20
        found = False
        while time.monotonic() < deadline and not found:
            inbox = await web_c.get("/mail")
            found = "rehearsal hello" in inbox.text
            if not found:
                await asyncio.sleep(0.5)
        assert found, "the message is not in the Inbox: " + rig.log("server")[-2000:]
    finally:
        await web_c.close()
        await mail_c.close()
    # ---- a second setup attempt on this database is refused
    cli = subprocess.run(  # noqa: S603
        [str(BIN / "pyexchange-admin"), "setup-url"],
        env=rig.env(setup_hooks=False),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert cli.returncode == 1 and "no setup is waiting" in cli.stderr, (cli.returncode, cli.stderr)
    assert port_closed(p["setup"])
    # ---- stop as systemd does: exit status 0
    server.terminate()
    assert server.wait(30) == 0, rig.log("server")[-2000:]
