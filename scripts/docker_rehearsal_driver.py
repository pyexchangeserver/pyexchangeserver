"""The two drivers of scripts/docker_rehearsal.sh.

``wizard``  runs INSIDE the container (``docker exec -i ... python -I - wizard TOKEN``, this file on
            stdin), because the rehearsal's test hooks (setup/testhooks.py) accept only loopback
            listeners. It drives the first-run wizard over HTTPS to its end (fake DNS from the hooks
            file, a fake ACME process, the real port-80 listener) and prints the admin's two-step
            secret as one JSON line.
``normal``  runs on the HOST against the published loopback ports once the container serves
            normally: EAS and webmail on one port by Host, SMTP with STARTTLS verified against the
            issued chain, a delivery into the Inbox, the admin elevation, and with ``--apply`` a
            settings Apply (the server restarts itself; the shell script watches the restart).

Nothing here tests the wizard's pages (tests/rehearsal does that); it asserts only what the
container needs: every step works from an image that cannot write outside /data and /tmp.
"""

from __future__ import annotations

import asyncio
import json
import re
import smtplib
import socket
import ssl
import sys
import time
from datetime import UTC, datetime
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import aiohttp
from aiohttp.abc import AbstractResolver

from pyexchangeserver.web.core import totp

DOMAIN = "example.test"
MAIL_HOST = f"mail.{DOMAIN}"
WEBMAIL_HOST = f"webmail.{DOMAIN}"
ADDRESS = f"admin@{DOMAIN}"
PASSWORD = "docker rehearsal passphrase of many words"
CSRF_META = re.compile(r'name="csrf-token" content="([^"]+)"')
CSRF_INPUT = re.compile(r'name="csrf_token" value="([^"]+)"')
HOOKS = Path("/data/hooks.json")


class Loopback(AbstractResolver):
    """Every name is this machine, on the port the caller connects to."""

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


class Page:
    def __init__(self, status: int, headers: Any, text: str) -> None:
        self.status, self.headers, self.text = status, headers, text


class Client:
    def __init__(self, base: str, origin: str, ssl_context: ssl.SSLContext | bool) -> None:
        self.base, self.origin, self.csrf = base, origin, ""
        jar = aiohttp.CookieJar(unsafe=True)
        connector = aiohttp.TCPConnector(ssl=ssl_context, resolver=Loopback())
        self.http = aiohttp.ClientSession(connector=connector, cookie_jar=jar)

    async def get(self, path: str) -> Page:
        async with self.http.get(self.base + path, allow_redirects=False) as resp:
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
    assert page.status == status, f"{what}: {page.status} (wanted {status}): {page.text[:500]}"


def ok(message: str) -> None:
    print(f"ok: {message}", flush=True)


def fresh_code(state: dict[str, Any]) -> str:
    """A code the server has not seen: a step after the last one used, inside the window."""
    while True:
        now = totp.step_at(datetime.now(UTC))
        if now + 1 > state.get("last", 0):
            state["last"] = now + 1
            return totp.code_for_step(state["secret"], now + 1)
        time.sleep(1)


# ---- inside the container: the wizard ----


async def wizard(token: str, setup_port: int) -> dict[str, Any]:
    base = f"https://127.0.0.1:{setup_port}"
    insecure = ssl.create_default_context()
    insecure.check_hostname, insecure.verify_mode = False, ssl.CERT_NONE
    c = Client(base, base, insecure)
    state: dict[str, Any] = {}
    try:
        first = await c.get("/")
        assert first.status == 200 and 'name="token"' in first.text
        denied = await c.get("/step/domain")
        assert 'name="token"' in denied.text or denied.status in (303, 401, 403, 404)
        expect(await c.post("/token", {"token": token}, csrf=False), 303, "token")
        await c.get("/")
        await c.get("/step/preflight")
        expect(await c.get("/step/preflight/run"), 200, "preflight run")
        expect(await c.post("/step/preflight"), 303, "preflight done")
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
        ok("wizard: token, preflight, domain (the DKIM key is made under /data/dkim)")
        hooks = json.loads(HOOKS.read_text(encoding="utf-8"))
        hooks["dns"] = {f"{MAIL_HOST}|A": ["203.0.113.10"], f"{WEBMAIL_HOST}|A": ["203.0.113.10"]}
        HOOKS.write_text(json.dumps(hooks), encoding="utf-8")
        await c.get("/step/dns")
        matrix = await c.get("/step/dns/matrix")
        expect(matrix, 200, "dns matrix")
        zone = await c.get("/step/dns/zone")
        expect(zone, 200, "zone file")
        assert f"mail._domainkey.{DOMAIN}" in zone.text
        expect(await c.post("/step/dns"), 303, "dns done")
        ok("wizard: DNS step (fake DNS table)")
        await c.get("/step/tls")
        expect(
            await c.post("/step/tls", {"mode": "letsencrypt", "email": ADDRESS}), 200, "tls start"
        )
        status = Page(0, {}, "")
        for _ in range(120):
            status = await c.get("/step/tls/status")
            if 'name="csrf_token"' in status.text and "/step/tls/done" in status.text:
                break
            await asyncio.sleep(0.5)
        else:
            raise AssertionError("the certificate was never issued: " + status.text[:600])
        expect(await c.post("/step/tls/done"), 303, "tls done")
        ok("wizard: certificate issued by the fake ACME over the real port-80 listener")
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
        page = await c.get("/step/twostep")
        secret = re.search(r'two-step-secret">([^<]+)<', page.text)
        assert secret, page.text[:600]
        state["secret"] = secret.group(1).replace(" ", "").replace("-", "")
        code = totp.code_for_step(state["secret"], totp.step_at(datetime.now(UTC)))
        state["last"] = totp.step_at(datetime.now(UTC))
        expect(await c.post("/step/twostep", {"code": code}), 303, "two-step code")
        recovery = await c.get("/step/twostep")
        expect(recovery, 200, "recovery codes page")
        expect(await c.post("/step/twostep/ack", {"saved": "1"}), 303, "recovery ack")
        ok("wizard: first account and two-step")
        expect(await c.post("/step/components"), 303, "components done")
        fin = await c.get("/step/finish")
        expect(fin, 200, "finish page")
        assert "Not done yet" not in fin.text
        expect(await c.post("/finish"), 200, "finish")
        ok("wizard: finish (the process now exits with status 0)")
    finally:
        await c.close()
    return {"password": PASSWORD, "secret": state["secret"], "last": state["last"]}


# ---- on the host: normal mode through the published loopback ports ----


async def normal(https_port: int, smtp_port: int, ca: str, secret: str, apply: bool) -> None:
    context = ssl.create_default_context(cafile=ca)  # the issued chain, verified
    # the Origin is the public one (no port), as the real name on 443 would send
    web_c = Client(f"https://{WEBMAIL_HOST}:{https_port}", f"https://{WEBMAIL_HOST}", context)
    mail_c = Client(f"https://{MAIL_HOST}:{https_port}", f"https://{MAIL_HOST}", context)
    state: dict[str, Any] = {"secret": secret, "last": totp.step_at(datetime.now(UTC)) + 2}
    try:
        sign = await web_c.get("/signin")
        expect(sign, 200, "web sign-in page")
        assert "Sign in" in sign.text
        ok("normal mode: webmail sign-in page, certificate verified against the issued chain")
        eas = await mail_c.get("/Microsoft-Server-ActiveSync")
        assert eas.status in (401, 405), eas.status
        options = await mail_c.http.options(
            f"{mail_c.base}/Microsoft-Server-ActiveSync",
            headers={"Authorization": aiohttp.encode_basic_auth(ADDRESS, PASSWORD)},
        )
        assert options.status == 200 and "MS-Server-ActiveSync" in options.headers
        assert (await mail_c.get("/signin")).status != 200  # the web UI is not on the mail host
        ok("normal mode: EAS (OPTIONS with credentials) and webmail answer on ONE port, by Host")
        for client in (web_c, mail_c):
            for path in ("/step/preflight", "/token", "/finish"):
                assert (await client.get(path)).status in (404, 405, 401), path
        ok("normal mode: the setup routes are gone")
        await web_c.get("/signin")
        r = await web_c.post("/signin", {"username": ADDRESS, "password": PASSWORD})
        assert r.status == 303, (r.status, r.text[:300])
        r = await web_c.post("/signin/code", {"code": fresh_code(state)})
        assert r.status == 303, (r.status, r.text[:300])
        await web_c.get("/admin/elevate")
        r = await web_c.post(
            "/admin/elevate", {"password": PASSWORD, "code": fresh_code(state), "next": "/admin"}
        )
        assert r.status == 303, (r.status, r.text[:300])
        dash = await web_c.get("/admin")
        expect(dash, 200, "admin dashboard")
        ok("normal mode: sign-in with two-step and the admin elevation")

        msg = EmailMessage()
        msg["From"] = "friend@elsewhere.example"
        msg["To"] = ADDRESS
        msg["Subject"] = "docker rehearsal hello"
        msg["Message-ID"] = "<docker-rehearsal-1@elsewhere.example>"
        msg["Date"] = "Sat, 07 Nov 2026 12:00:00 +0000"
        msg.set_content("It arrived through the container's published port.")

        def deliver() -> dict[str, tuple[int, bytes]]:
            relaxed = ssl.create_default_context(cafile=ca)
            relaxed.check_hostname = False  # the name was verified through the web port above
            with smtplib.SMTP("127.0.0.1", smtp_port, timeout=30) as smtp:
                smtp.ehlo("client.example")
                assert smtp.has_extn("starttls")
                smtp.starttls(context=relaxed)
                smtp.ehlo("client.example")
                return smtp.send_message(msg)

        assert await asyncio.to_thread(deliver) == {}
        found = False
        for _ in range(60):
            inbox = await web_c.get("/mail")
            if "docker rehearsal hello" in inbox.text:
                found = True
                break
            await asyncio.sleep(0.5)
        assert found, "the message is not in the Inbox"
        ok("normal mode: SMTP with STARTTLS took a message and it is in the Inbox")

        if apply:
            await web_c.get("/admin/settings")
            r = await web_c.post("/admin/settings", {"s-LOG_LEVEL": "DEBUG"})
            assert r.status == 303, (r.status, r.text[:300])
            page = await web_c.get("/admin/settings")
            assert "Apply and restart" in page.text, "no Apply button in the container"
            assert "systemctl" not in page.text
            r = await web_c.post("/admin/settings/apply")
            assert r.status == 303, (r.status, r.text[:300])
            ok("settings Apply posted: the container's server restarts itself (the script watches)")
    finally:
        await web_c.close()
        await mail_c.close()


def main() -> int:
    args = sys.argv[1:]
    if args and args[0] == "wizard":
        result = asyncio.run(wizard(args[1], int(args[2])))
        print("RESULT " + json.dumps(result), flush=True)
        return 0
    if args and args[0] == "normal":
        asyncio.run(normal(int(args[1]), int(args[2]), args[3], args[4], "--apply" in args))
        return 0
    print("usage: wizard TOKEN SETUP_PORT | normal HTTPS_PORT SMTP_PORT CA SECRET [--apply]")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
