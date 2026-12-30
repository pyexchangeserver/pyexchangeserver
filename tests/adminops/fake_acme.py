"""An in-process ACME server (RFC 8555) that checks what the client sends, for real.

It verifies every JWS (ES256 signature, the url header, a fresh single-use nonce, jwk for the
account request and kid afterwards), validates HTTP-01 by fetching the client's answer from the
responder's web server, checks the CSR's signature and names, and signs with a test CA.
"""

from __future__ import annotations

import asyncio
import json
import secrets
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import aiohttp
from aiohttp import web
from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from cryptography.x509.oid import NameOID

from pyexchangeserver.adminops.acme import b64url, b64url_decode

NONCE_HEADERS = web.RequestKey("nonce_headers", dict)
JWK = web.RequestKey("jwk", dict)


def in_the_second_certificate(chain: bytes) -> int:
    """A place in ``chain`` with the whole first certificate and a part of the second before it."""
    return chain.index(b"BEGIN CERTIFICATE", chain.index(b"END CERTIFICATE")) + 120


class FakeAcme:
    def __init__(self, challenge_base: str) -> None:
        self.challenge_base = challenge_base  # where "port 80" of the client's host is
        self.nonces: set[str] = set()
        self.accounts: dict[str, dict[str, str]] = {}  # kid -> jwk
        self.orders: dict[str, dict[str, Any]] = {}
        self.authzs: dict[str, dict[str, Any]] = {}
        self.certs: dict[str, bytes] = {}
        self.base = ""
        self.log: list[str] = []
        self.reject_nonce_times = 0  # answer badNonce to this many signed POSTs
        self.fail_challenge: str | None = None  # detail to give instead of validating
        self.rate_limit_new_order = False
        self.processing_polls = 1  # how many times the order says "processing" after finalize
        self.cert_days = 90
        self.chain_in_pieces = False  # the chain comes in two pieces, cut in its second certificate
        self.damage: Callable[[bytes], bytes] = lambda chain: chain  # what the download makes of it
        self.csr_names: list[str] = []
        self.ca_key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Fake CA")])
        now = datetime.now(UTC)
        self.ca_cert = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(self.ca_key.public_key())
            .serial_number(1)
            .not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=3650))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .sign(self.ca_key, hashes.SHA256())
        )

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/directory", self.directory)
        app.router.add_get("/new-nonce", self.new_nonce)
        app.router.add_post("/new-acct", self.new_acct)
        app.router.add_post("/new-order", self.new_order)
        app.router.add_post("/authz/{n}", self.authz)
        app.router.add_post("/chall/{n}", self.chall)
        app.router.add_post("/order/{n}", self.order)
        app.router.add_post("/finalize/{n}", self.finalize)
        app.router.add_post("/cert/{n}", self.cert)
        return app

    # -- plumbing -------------------------------------------------------------------------------

    def _nonce_headers(self) -> dict[str, str]:
        nonce = secrets.token_urlsafe(16)
        self.nonces.add(nonce)
        return {"Replay-Nonce": nonce}

    @staticmethod
    def _problem(status: int, kind: str, detail: str, headers: dict[str, str]) -> web.Response:
        return web.Response(
            status=status,
            text=json.dumps({"type": f"urn:ietf:params:acme:error:{kind}", "detail": detail}),
            content_type="application/problem+json",
            headers=headers,
        )

    async def _verified(
        self, request: web.Request, *, want_kid: bool
    ) -> tuple[Any, web.Response | None]:
        """Check the JWS of ``request``; return (payload, None) or (None, error response)."""
        headers = self._nonce_headers()
        env = await request.json()
        protected = json.loads(b64url_decode(env["protected"]))
        url = str(request.url)
        if request.headers.get("Content-Type") != "application/jose+json":
            return None, self._problem(415, "malformed", "bad content type", headers)
        if protected.get("alg") != "ES256" or protected.get("url") != url:
            return None, self._problem(
                400, "malformed", f"url/alg mismatch {protected.get('url')}", headers
            )
        if self.reject_nonce_times > 0:
            self.reject_nonce_times -= 1
            self.nonces.discard(protected.get("nonce"))
            return None, self._problem(400, "badNonce", "nonce rejected for the test", headers)
        if protected.get("nonce") not in self.nonces:
            return None, self._problem(400, "badNonce", "unknown or reused nonce", headers)
        self.nonces.discard(protected["nonce"])
        if want_kid:
            if "jwk" in protected or protected.get("kid") not in self.accounts:
                return None, self._problem(401, "unauthorized", "need a known kid", headers)
            jwk = self.accounts[protected["kid"]]
        else:
            if "kid" in protected or "jwk" not in protected:
                return None, self._problem(400, "malformed", "need a jwk", headers)
            jwk = protected["jwk"]
        public = ec.EllipticCurvePublicNumbers(
            int.from_bytes(b64url_decode(jwk["x"]), "big"),
            int.from_bytes(b64url_decode(jwk["y"]), "big"),
            ec.SECP256R1(),
        ).public_key()
        raw = b64url_decode(env["signature"])
        if len(raw) != 64:
            return None, self._problem(400, "malformed", "signature must be r||s", headers)
        der = encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
        try:
            public.verify(
                der, f"{env['protected']}.{env['payload']}".encode(), ec.ECDSA(hashes.SHA256())
            )
        except InvalidSignature:
            return None, self._problem(400, "malformed", "JWS verification failed", headers)
        payload = json.loads(b64url_decode(env["payload"])) if env["payload"] else None
        request[NONCE_HEADERS] = headers
        request[JWK] = jwk
        return payload, None

    def _url(self, path: str) -> str:
        return self.base + path

    def _json(
        self, request: web.Request, body: dict[str, Any], status: int = 200, **extra: str
    ) -> web.Response:
        return web.json_response(body, status=status, headers={**request[NONCE_HEADERS], **extra})

    # -- endpoints ------------------------------------------------------------------------------

    async def directory(self, request: web.Request) -> web.Response:
        return web.json_response(
            {
                "newNonce": self._url("/new-nonce"),
                "newAccount": self._url("/new-acct"),
                "newOrder": self._url("/new-order"),
            }
        )

    async def new_nonce(self, request: web.Request) -> web.Response:
        return web.Response(status=200, headers=self._nonce_headers())

    async def new_acct(self, request: web.Request) -> web.Response:
        payload, err = await self._verified(request, want_kid=False)
        if err:
            return err
        assert payload["termsOfServiceAgreed"] is True
        jwk = request[JWK]
        kid = self._url("/acct/" + b64url(json.dumps(jwk, sort_keys=True).encode())[:12])
        self.accounts[kid] = jwk
        self.log.append("new-acct")
        return self._json(request, {"status": "valid"}, 201, Location=kid)

    async def new_order(self, request: web.Request) -> web.Response:
        payload, err = await self._verified(request, want_kid=True)
        if err:
            return err
        if self.rate_limit_new_order:
            headers = dict(request[NONCE_HEADERS])
            headers["Retry-After"] = "3600"
            return self._problem(429, "rateLimited", "too many new orders recently", headers)
        names = [i["value"] for i in payload["identifiers"] if i["type"] == "dns"]
        n = str(len(self.orders) + 1)
        authz_urls = []
        for i, name in enumerate(names):
            aid = f"{n}-{i}"
            token = secrets.token_urlsafe(24)
            self.authzs[aid] = {
                "name": name,
                "token": token,
                "status": "pending",
                "error": None,
                "jwk": request[JWK],
            }
            authz_urls.append(self._url(f"/authz/{aid}"))
        self.orders[n] = {
            "names": names,
            "authz": [f"{n}-{i}" for i in range(len(names))],
            "status": "pending",
            "polls": 0,
        }
        self.log.append("new-order")
        body = {
            "status": "pending",
            "identifiers": payload["identifiers"],
            "authorizations": authz_urls,
            "finalize": self._url(f"/finalize/{n}"),
        }
        return self._json(request, body, 201, Location=self._url(f"/order/{n}"))

    def _authz_body(self, aid: str) -> dict[str, Any]:
        a = self.authzs[aid]
        chall: dict[str, Any] = {
            "type": "http-01",
            "url": self._url(f"/chall/{aid}"),
            "token": a["token"],
            "status": a["status"],
        }
        if a["error"]:
            chall["error"] = {
                "type": "urn:ietf:params:acme:error:unauthorized",
                "detail": a["error"],
            }
        return {
            "status": a["status"],
            "identifier": {"type": "dns", "value": a["name"]},
            "challenges": [{"type": "dns-01", "url": "x", "token": "y"}, chall],
        }

    async def authz(self, request: web.Request) -> web.Response:
        payload, err = await self._verified(request, want_kid=True)
        if err:
            return err
        assert payload is None  # POST-as-GET
        return self._json(request, self._authz_body(request.match_info["n"]))

    async def chall(self, request: web.Request) -> web.Response:
        payload, err = await self._verified(request, want_kid=True)
        if err:
            return err
        assert payload == {}
        aid = request.match_info["n"]
        a = self.authzs[aid]
        thumb = b64url(
            __import__("hashlib")
            .sha256(json.dumps(a["jwk"], sort_keys=True, separators=(",", ":")).encode())
            .digest()
        )
        expected = f"{a['token']}.{thumb}"
        if self.fail_challenge:
            a["status"], a["error"] = "invalid", self.fail_challenge
        else:
            try:
                async with (
                    aiohttp.ClientSession() as s,
                    s.get(f"{self.challenge_base}/.well-known/acme-challenge/{a['token']}") as r,
                ):
                    got = (await r.text()) if r.status == 200 else None
            except aiohttp.ClientError:
                got = None
            if got == expected:
                a["status"] = "valid"
            else:
                a["status"], a["error"] = (
                    "invalid",
                    f"Invalid response from http://{a['name']}/.well-known/acme-challenge/{a['token']}",
                )
        return self._json(request, {"type": "http-01", "status": "processing"})

    def _order_body(self, n: str) -> dict[str, Any]:
        o = self.orders[n]
        valid = all(self.authzs[a]["status"] == "valid" for a in o["authz"])
        if o["status"] == "pending" and valid:
            o["status"] = "ready"
        body: dict[str, Any] = {
            "status": o["status"],
            "finalize": self._url(f"/finalize/{n}"),
            "authorizations": [],
        }
        if o["status"] == "processing":
            o["polls"] += 1
            if o["polls"] > self.processing_polls:
                o["status"] = "valid"
                body["status"] = "valid"
        if o["status"] == "valid":
            body["certificate"] = self._url(f"/cert/{n}")
        return body

    async def order(self, request: web.Request) -> web.Response:
        payload, err = await self._verified(request, want_kid=True)
        if err:
            return err
        return self._json(request, self._order_body(request.match_info["n"]))

    async def finalize(self, request: web.Request) -> web.Response:
        payload, err = await self._verified(request, want_kid=True)
        if err:
            return err
        n = request.match_info["n"]
        o = self.orders[n]
        if o["status"] != "ready":
            return self._problem(403, "orderNotReady", "order is not ready", request[NONCE_HEADERS])
        csr = x509.load_der_x509_csr(b64url_decode(payload["csr"]))
        if not csr.is_signature_valid:
            return self._problem(400, "badCSR", "CSR signature invalid", request[NONCE_HEADERS])
        san = csr.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        names = san.get_values_for_type(x509.DNSName)
        if sorted(names) != sorted(o["names"]):
            return self._problem(
                400, "badCSR", "CSR names differ from the order", request[NONCE_HEADERS]
            )
        self.csr_names = names
        now = datetime.now(UTC)
        leaf = (
            x509.CertificateBuilder()
            .subject_name(csr.subject)
            .issuer_name(self.ca_cert.subject)
            .public_key(csr.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=5))
            .not_valid_after(now + timedelta(days=self.cert_days))
            .add_extension(
                x509.SubjectAlternativeName([x509.DNSName(x) for x in names]), critical=False
            )
            .sign(self.ca_key, hashes.SHA256())
        )
        self.certs[n] = leaf.public_bytes(serialization.Encoding.PEM) + self.ca_cert.public_bytes(
            serialization.Encoding.PEM
        )
        o["status"] = "processing"
        o["polls"] = 0
        self.log.append("finalize")
        return self._json(
            request, {"status": "processing", "finalize": self._url(f"/finalize/{n}")}
        )

    async def cert(self, request: web.Request) -> web.StreamResponse:
        payload, err = await self._verified(request, want_kid=True)
        if err:
            return err
        assert request.headers.get("Accept") == "application/pem-certificate-chain"
        chain = self.damage(self.certs[request.match_info["n"]])
        response = web.StreamResponse(headers=request[NONCE_HEADERS])
        response.content_type = "application/pem-certificate-chain"
        response.content_length = len(chain)
        await response.prepare(request)
        cut = in_the_second_certificate(chain) if self.chain_in_pieces else len(chain)
        await response.write(chain[:cut])
        if cut < len(chain):
            await asyncio.sleep(0.1)  # (the first piece has arrived and been read by itself)
            await response.write(chain[cut:])
        await response.write_eof()
        return response
