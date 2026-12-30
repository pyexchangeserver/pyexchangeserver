"""An ACME v2 client (RFC 8555), HTTP-01 only, on ``cryptography`` and ``aiohttp``.

It turns a list of domain names into a certificate chain and a private key. The caller serves the
challenge on port 80 by asking a ``ChallengeResponder`` (token -> key authorisation); this module
runs no listener of its own. Nothing here imports the web, EAS or EWS packages.

    responder = ChallengeResponder()
    client = AcmeClient(responder, directory_url=LETSENCRYPT_STAGING)
    issued = await client.obtain_certificate(["mail.example.com", "webmail.example.com"])
    CertStore(state_dir / "tls").save(issued)

Directory URL is a parameter: Let's Encrypt production by default, staging for trials.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import os
import re
import ssl
import tempfile
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

import aiohttp
from aiohttp import web
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.x509.oid import NameOID

LETSENCRYPT_PRODUCTION = "https://acme-v02.api.letsencrypt.org/directory"
LETSENCRYPT_STAGING = "https://acme-staging-v02.api.letsencrypt.org/directory"

RENEW_WHEN_DAYS_LEFT = 30
MAX_BAD_NONCE_RETRIES = 3
MAX_RESPONSE_BYTES = 256 * 1024  # a certificate chain is a few kilobytes; nothing here is larger
_TOKEN = re.compile(r"^[A-Za-z0-9_-]{1,256}$")
_DOMAIN = re.compile(r"^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")


# --------------------------------------------------------------------------------------------
# Errors


class AcmeError(Exception):
    """The ACME server refused, or answered something we cannot use."""

    def __init__(self, message: str, *, problem_type: str = "", status: int = 0) -> None:
        super().__init__(message)
        self.problem_type = problem_type
        self.status = status


class RateLimited(AcmeError):  # noqa: N818
    """HTTP 429. ``retry_after`` is the seconds the server asked us to wait, if it said."""

    def __init__(self, message: str, *, retry_after: float | None, problem_type: str = "") -> None:
        super().__init__(message, problem_type=problem_type, status=429)
        self.retry_after = retry_after


class ChallengeFailed(AcmeError):  # noqa: N818
    """The server could not validate a name (for HTTP-01: it could not fetch our answer)."""

    def __init__(self, domain: str, detail: str) -> None:
        super().__init__(
            f"Let's Encrypt could not verify {domain}: {detail} "
            f"Check that {domain} points at this server and that port 80 is reachable from "
            f"the internet.",
        )
        self.domain = domain
        self.detail = detail


# --------------------------------------------------------------------------------------------
# JOSE helpers


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class AccountKey:
    """The account's ES256 (P-256) key: signs requests, gives the JWK and its thumbprint."""

    def __init__(self, key: ec.EllipticCurvePrivateKey) -> None:
        self._key = key

    @classmethod
    def generate(cls) -> AccountKey:
        return cls(ec.generate_private_key(ec.SECP256R1()))

    @classmethod
    def from_pem(cls, pem: bytes) -> AccountKey:
        key = serialization.load_pem_private_key(pem, password=None)
        if not isinstance(key, ec.EllipticCurvePrivateKey) or key.curve.name != "secp256r1":
            raise AcmeError("The ACME account key is not an ES256 (P-256) key.")
        return cls(key)

    def to_pem(self) -> bytes:
        return self._key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )

    @property
    def jwk(self) -> dict[str, str]:
        numbers = self._key.public_key().public_numbers()
        return {
            "crv": "P-256",
            "kty": "EC",
            "x": b64url(numbers.x.to_bytes(32, "big")),
            "y": b64url(numbers.y.to_bytes(32, "big")),
        }

    @property
    def thumbprint(self) -> str:
        """RFC 7638: SHA-256 over the JWK with its members sorted and no spaces."""
        canonical = json.dumps(self.jwk, sort_keys=True, separators=(",", ":"))
        return b64url(hashlib.sha256(canonical.encode()).digest())

    def sign(self, data: bytes) -> bytes:
        r, s = decode_dss_signature(self._key.sign(data, ec.ECDSA(hashes.SHA256())))
        return r.to_bytes(32, "big") + s.to_bytes(32, "big")

    def key_authorization(self, token: str) -> str:
        return f"{token}.{self.thumbprint}"


# --------------------------------------------------------------------------------------------
# Files


def _write_beside(path: Path, data: bytes, mode: int) -> Path:
    """``data`` on the disk in a temporary file beside ``path``, ready to be renamed over it. The
    file is made with its final mode: a private key is never world-readable, not even for an
    instant."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(handle.fileno(), mode)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise
    return Path(tmp_name)


def _sync_directory(directory: Path) -> None:
    dir_fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def write_atomic(path: Path, data: bytes, mode: int = 0o644) -> None:
    """Write ``data`` so that a reader sees the old file or the new one, never half of it."""
    new = _write_beside(path, data, mode)
    try:
        os.replace(new, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(new)
        raise
    _sync_directory(path.parent)


@dataclass(frozen=True)
class IssuedCertificate:
    domains: tuple[str, ...]
    chain_pem: bytes  # leaf first, then the intermediates
    key_pem: bytes
    not_after: datetime


def leaf_info(chain_pem: bytes) -> tuple[datetime, frozenset[str]]:
    """Expiry and DNS names (the SAN) of the first certificate in a PEM chain."""
    cert = x509.load_pem_x509_certificate(chain_pem)
    try:
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName)
        names = frozenset(n.lower() for n in san.value.get_values_for_type(x509.DNSName))
    except x509.ExtensionNotFound:
        names = frozenset()
    return cert.not_valid_after_utc, names


def load_pair(chain_path: Path, key_path: Path) -> None:
    """Load a certificate chain and its key as the listeners do at start; raises when they would.

    A chain that is cut behind its first certificate still names the hosts and a date months away,
    so only this shows that a server started with it would end with an SSL error. ``OSError`` for a
    file that is missing or cannot be read, ``ssl.SSLError`` or ``ValueError`` for a pair that is
    damaged or does not belong together."""
    x509.load_pem_x509_certificates(chain_path.read_bytes())
    ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(chain_path, key_path)


def needs_renewal(
    chain_pem: bytes | None,
    domains: list[str],
    *,
    now: datetime | None = None,
    days_left: int = RENEW_WHEN_DAYS_LEFT,
) -> bool:
    """True when there is no certificate, it covers other names, or it expires soon. This looks at
    the first certificate alone: :meth:`CertStore.due` asks too whether the pair can be loaded."""
    if not chain_pem:
        return True
    try:
        not_after, names = leaf_info(chain_pem)
    except ValueError:
        return True
    if names != frozenset(d.lower() for d in domains):
        return True
    current = now or datetime.now(UTC)
    return not_after - current <= timedelta(days=days_left)


class CertStore:
    """Where the account key and the certificate live: files under one directory."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.account_key_path = directory / "acme-account.key"
        self.chain_path = directory / "fullchain.pem"
        self.key_path = directory / "privkey.pem"

    def load_or_create_account_key(self) -> AccountKey:
        try:
            return AccountKey.from_pem(self.account_key_path.read_bytes())
        except FileNotFoundError:
            key = AccountKey.generate()
            write_atomic(self.account_key_path, key.to_pem(), 0o600)
            return key

    def current_chain(self) -> bytes | None:
        try:
            return self.chain_path.read_bytes()
        except FileNotFoundError:
            return None

    def usable(self) -> bool:
        """Whether a server started now would come up with the stored pair."""
        try:
            load_pair(self.chain_path, self.key_path)
        except (FileNotFoundError, ssl.SSLError, ValueError):
            return False
        return True

    def due(self, domains: list[str], *, now: datetime | None = None) -> bool:
        """Whether to order a certificate: :func:`needs_renewal` of the stored one, or a pair no
        server could start with, whatever its first certificate says."""
        return needs_renewal(self.current_chain(), domains, now=now) or not self.usable()

    def save(self, issued: IssuedCertificate) -> None:
        """Put the new pair in the place of the old one, or leave the old one as it is.

        Both files are written and loaded together before either takes its place, so a damaged
        download is refused here and not by the next start. Key first, chain last: a watcher that
        reloads on the chain finds the key in place. When the chain cannot follow its key, the old
        key goes back: the old chain beside the new key would keep the server from starting."""
        waiting: list[Path] = []
        try:
            key = _write_beside(self.key_path, issued.key_pem, 0o600)
            waiting.append(key)
            chain = _write_beside(self.chain_path, issued.chain_pem, 0o644)
            waiting.append(chain)
            try:
                load_pair(chain, key)
            except (ssl.SSLError, ValueError) as exc:
                raise AcmeError(
                    "The certificate that came back is damaged or does not fit its key. "
                    "It was not stored."
                ) from exc
            old_key = None
            if self.key_path.exists():
                old_key = _write_beside(self.key_path, self.key_path.read_bytes(), 0o600)
                waiting.append(old_key)
            os.replace(key, self.key_path)
            try:
                os.replace(chain, self.chain_path)
            except BaseException:
                if old_key is not None:
                    os.replace(old_key, self.key_path)
                raise
        finally:
            for path in waiting:
                with contextlib.suppress(OSError):
                    os.unlink(path)
        _sync_directory(self.directory)


# --------------------------------------------------------------------------------------------
# The challenge responder


class ChallengeResponder:
    """Holds the HTTP-01 answers while an order is validated.

    The port-80 handler calls ``answer(token)`` for ``/.well-known/acme-challenge/<token>`` and
    sends the result back as ``text/plain``; ``None`` means "not ours" (answer 404).
    """

    def __init__(self) -> None:
        self._answers: dict[str, str] = {}

    def add(self, token: str, key_authorization: str) -> None:
        if not _TOKEN.match(token):
            raise AcmeError("The server sent an unusable challenge token.")
        self._answers[token] = key_authorization

    def remove(self, token: str) -> None:
        self._answers.pop(token, None)

    def answer(self, token: str) -> str | None:
        return self._answers.get(token)

    async def aiohttp_handler(self, request: web.Request) -> web.Response:
        found = self.answer(request.match_info.get("token", ""))
        if found is None:
            return web.Response(status=404, text="not found")
        return web.Response(text=found, content_type="text/plain")


# --------------------------------------------------------------------------------------------
# The client


@dataclass
class _Reply:
    status: int
    headers: Any
    body: bytes

    def json(self) -> dict[str, Any]:
        try:
            data = json.loads(self.body or b"{}")
        except ValueError as exc:
            raise AcmeError("The ACME server sent something that is not JSON.") from exc
        if not isinstance(data, dict):
            raise AcmeError("The ACME server sent an unexpected answer.")
        return data


def _retry_after(value: str | None) -> float | None:
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return float(min(int(value), 10**7))
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    return max(0.0, (when - datetime.now(UTC)).total_seconds())


@dataclass
class AcmeClient:
    responder: ChallengeResponder
    directory_url: str = LETSENCRYPT_PRODUCTION
    account_key: AccountKey = field(default_factory=AccountKey.generate)
    contact_email: str | None = None
    session: aiohttp.ClientSession | None = None
    poll_interval: float = 2.0
    poll_timeout: float = 120.0
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    _directory: dict[str, Any] | None = field(default=None, init=False, repr=False)
    _nonce: str | None = field(default=None, init=False, repr=False)
    _kid: str | None = field(default=None, init=False, repr=False)

    # -- transport ---------------------------------------------------------------------------

    async def _http(self, method: str, url: str, **kw: Any) -> _Reply:
        own = self.session is None
        session = self.session or aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30))
        try:
            async with session.request(method, url, allow_redirects=False, **kw) as resp:
                body = bytearray()
                # One read gives what has arrived so far; the answer is over when it gives nothing.
                while piece := await resp.content.read(MAX_RESPONSE_BYTES + 1 - len(body)):
                    body += piece
                    if len(body) > MAX_RESPONSE_BYTES:
                        raise AcmeError("The ACME server sent an oversized answer.")
                return _Reply(resp.status, resp.headers, bytes(body))
        except aiohttp.ClientError as exc:
            raise AcmeError(f"Could not reach the ACME server ({exc.__class__.__name__}).") from exc
        finally:
            if own:
                await session.close()

    async def _get_directory(self) -> dict[str, Any]:
        if self._directory is None:
            reply = await self._http("GET", self.directory_url)
            if reply.status != 200:
                raise AcmeError(f"The ACME directory answered {reply.status}.", status=reply.status)
            directory = reply.json()
            for needed in ("newNonce", "newAccount", "newOrder"):
                if not isinstance(directory.get(needed), str):
                    raise AcmeError(f"The ACME directory lacks {needed}.")
            self._directory = directory
        return self._directory

    async def _fresh_nonce(self) -> str:
        directory = await self._get_directory()
        reply = await self._http("HEAD", directory["newNonce"])
        nonce = reply.headers.get("Replay-Nonce")
        if not nonce:
            raise AcmeError("The ACME server gave no nonce.")
        return nonce

    async def _post(
        self, url: str, payload: dict[str, Any] | None, *, accept_pem: bool = False
    ) -> _Reply:
        """A signed POST (``payload=None`` is POST-as-GET), retried when the nonce was stale."""
        for attempt in range(MAX_BAD_NONCE_RETRIES + 1):
            nonce, self._nonce = self._nonce, None
            if nonce is None:
                nonce = await self._fresh_nonce()
            protected: dict[str, Any] = {"alg": "ES256", "nonce": nonce, "url": url}
            if self._kid:
                protected["kid"] = self._kid
            else:
                protected["jwk"] = self.account_key.jwk
            head = b64url(json.dumps(protected).encode())
            body = "" if payload is None else b64url(json.dumps(payload).encode())
            signature = self.account_key.sign(f"{head}.{body}".encode())
            envelope = {"protected": head, "payload": body, "signature": b64url(signature)}
            headers = {"Content-Type": "application/jose+json"}
            if accept_pem:
                headers["Accept"] = "application/pem-certificate-chain"
            reply = await self._http("POST", url, data=json.dumps(envelope), headers=headers)
            self._nonce = reply.headers.get("Replay-Nonce") or None
            if reply.status < 400:
                return reply
            problem = _problem(reply)
            if problem["type"].endswith(":badNonce") and attempt < MAX_BAD_NONCE_RETRIES:
                continue
            if reply.status == 429 or problem["type"].endswith(":rateLimited"):
                raise RateLimited(
                    "Let's Encrypt is limiting requests: " + problem["detail"],
                    retry_after=_retry_after(reply.headers.get("Retry-After")),
                    problem_type=problem["type"],
                )
            raise AcmeError(
                f"The ACME server refused ({reply.status}): {problem['detail']}",
                problem_type=problem["type"],
                status=reply.status,
            )
        raise AcmeError("The ACME server kept rejecting our nonce.", problem_type="badNonce")

    # -- the protocol ------------------------------------------------------------------------

    async def ensure_account(self) -> str:
        if self._kid:
            return self._kid
        directory = await self._get_directory()
        payload: dict[str, Any] = {"termsOfServiceAgreed": True}
        if self.contact_email:
            payload["contact"] = [f"mailto:{self.contact_email}"]
        reply = await self._post(directory["newAccount"], payload)
        kid = reply.headers.get("Location")
        if not kid:
            raise AcmeError("The ACME server did not return an account address.")
        self._kid = kid
        return kid

    async def obtain_certificate(self, domains: list[str]) -> IssuedCertificate:
        """Order, validate over HTTP-01, finalise with a fresh key and a CSR, download the chain."""
        names = [d.strip().lower().rstrip(".") for d in domains]
        if not names or any(not _DOMAIN.match(n) for n in names):
            raise AcmeError("A certificate can be ordered only for valid host names.")
        names = list(dict.fromkeys(names))
        await self.ensure_account()
        directory = await self._get_directory()
        order_reply = await self._post(
            directory["newOrder"],
            {"identifiers": [{"type": "dns", "value": n} for n in names]},
        )
        order_url = order_reply.headers.get("Location")
        order = order_reply.json()
        if not order_url:
            raise AcmeError("The ACME server did not return an order address.")
        for authz_url in order.get("authorizations", []):
            await self._authorize(str(authz_url))
        order = await self._poll(order_url, {"ready", "valid"}, {"invalid"}, "the order")
        cert_key = ec.generate_private_key(ec.SECP256R1())
        csr = (
            x509.CertificateSigningRequestBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, names[0])]))
            .add_extension(
                x509.SubjectAlternativeName([x509.DNSName(n) for n in names]), critical=False
            )
            .sign(cert_key, hashes.SHA256())
        )
        if order.get("status") != "valid":
            fin = await self._post(
                str(order["finalize"]),
                {"csr": b64url(csr.public_bytes(serialization.Encoding.DER))},
            )
            order = fin.json()
        order = await self._poll(order_url, {"valid"}, {"invalid"}, "the order", first=order)
        cert_url = order.get("certificate")
        if not isinstance(cert_url, str):
            raise AcmeError("The ACME server issued no certificate address.")
        chain = await self._post(cert_url, None, accept_pem=True)
        if b"BEGIN CERTIFICATE" not in chain.body:
            raise AcmeError("The ACME server did not return a certificate chain.")
        not_after, issued_names = leaf_info(chain.body)
        if issued_names != frozenset(names):
            raise AcmeError("The issued certificate does not cover the names ordered.")
        key_pem = cert_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        return IssuedCertificate(tuple(names), chain.body, key_pem, not_after)

    async def _authorize(self, authz_url: str) -> None:
        authz = (await self._post(authz_url, None)).json()
        if authz.get("status") == "valid":
            return
        domain = str(authz.get("identifier", {}).get("value", "?"))
        challenge = next(
            (c for c in authz.get("challenges", []) if c.get("type") == "http-01"), None
        )
        if challenge is None:
            raise AcmeError(f"{domain} cannot be verified over HTTP (no http-01 challenge).")
        token = str(challenge["token"])
        self.responder.add(token, self.account_key.key_authorization(token))
        try:
            await self._post(str(challenge["url"]), {})
            await self._poll(authz_url, {"valid"}, {"invalid"}, domain, authz=True)
        finally:
            self.responder.remove(token)

    async def _poll(
        self,
        url: str,
        good: set[str],
        bad: set[str],
        what: str,
        *,
        authz: bool = False,
        first: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        deadline = time.monotonic() + self.poll_timeout
        body = first
        while True:
            if body is None:
                body = (await self._post(url, None)).json()
            status = body.get("status")
            if status in good:
                return body
            if status in bad:
                if authz:
                    raise ChallengeFailed(what, _challenge_error(body))
                raise AcmeError(f"{what} was rejected by the ACME server: {_problem_text(body)}")
            if time.monotonic() > deadline:
                raise AcmeError(f"Timed out waiting for {what} ({status}).")
            await self.sleep(self.poll_interval)
            body = None


def _problem(reply: _Reply) -> dict[str, str]:
    try:
        data = json.loads(reply.body or b"{}")
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    return {
        "type": str(data.get("type", ""))[:200],
        "detail": str(data.get("detail", f"HTTP {reply.status}"))[:500],
    }


def _problem_text(body: dict[str, Any]) -> str:
    err = body.get("error")
    return str(err.get("detail", "")) if isinstance(err, dict) else ""


def _challenge_error(authz: dict[str, Any]) -> str:
    for challenge in authz.get("challenges", []):
        err = challenge.get("error")
        if isinstance(err, dict) and err.get("detail"):
            return str(err["detail"])[:500]
    return "no reason given."


# --------------------------------------------------------------------------------------------
# The daily decision


async def renew_if_due(
    store: CertStore,
    responder: ChallengeResponder,
    domains: list[str],
    *,
    directory_url: str = LETSENCRYPT_PRODUCTION,
    contact_email: str | None = None,
    now: datetime | None = None,
    session: aiohttp.ClientSession | None = None,
) -> IssuedCertificate | None:
    """Issue and save a certificate if the stored one is missing, damaged, for other names or has
    30 days left."""
    if not store.due(domains, now=now):
        return None
    client = AcmeClient(
        responder,
        directory_url=directory_url,
        account_key=store.load_or_create_account_key(),
        contact_email=contact_email,
        session=session,
    )
    issued = await client.obtain_certificate(domains)
    store.save(issued)
    return issued
