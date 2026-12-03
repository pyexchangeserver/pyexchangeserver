"""Pick up a renewed TLS certificate without a restart.

The server builds ONE :class:`ssl.SSLContext` at startup and hands it to every TLS listener (SMTP
STARTTLS, SMTPS, the HTTPS listener). A Let's Encrypt cache that a reverse proxy maintains
repoints its ``live/`` symlinks at renewal, so the files change under the same configured paths.
:class:`CertWatcher` re-checks those paths every ``interval`` seconds and, when they changed,
calls ``load_cert_chain`` again on that *same* context object.

Why that is safe: ``SSLContext.load_cert_chain`` ends in ``SSL_CTX_use_certificate_chain_file`` /
``SSL_CTX_use_PrivateKey_file`` / ``SSL_CTX_check_private_key``; OpenSSL documents that a
connection (``SSL``) takes its certificate from the ``SSL_CTX`` when it is created, so the
replacement only affects NEW handshakes and an established connection keeps the material it was
set up with (openssl.org/docs/man3.0/man3/SSL_CTX_use_certificate.html). The new pair is first
loaded into a throwaway context, so a half-written file or a key/certificate mismatch never reaches
the live one; the final call runs on the event-loop thread (where every handshake of this process
runs), so it cannot race a handshake.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import ssl
from pathlib import Path

from .config import Config

logger = logging.getLogger("pyexchangeserver")

#: One hour; ``PYEXCHANGE_TLS_RELOAD_INTERVAL=0`` turns the watcher off.
DEFAULT_RELOAD_INTERVAL = 3600.0

Signature = tuple[tuple[str, int, int], tuple[str, int, int]]


def _file_sig(path: Path) -> tuple[str, int, int]:
    """Resolved real path, mtime (ns) and size: a symlink repoint changes the first, an in-place
    rewrite the others."""
    real = os.path.realpath(path)
    st = os.stat(real)
    return (real, st.st_mtime_ns, st.st_size)


def signature(cert: Path, key: Path) -> Signature:
    return (_file_sig(cert), _file_sig(key))


def describe_certificate(cert: Path) -> str:
    """``CN=…, notAfter=…, sha256=<16 hex>`` of the leaf certificate (no key material)."""
    text = cert.read_text(encoding="ascii", errors="replace")
    begin = text.index("-----BEGIN CERTIFICATE-----")
    end = text.index("-----END CERTIFICATE-----", begin) + len("-----END CERTIFICATE-----")
    pem = text[begin:end]
    der = ssl.PEM_cert_to_DER_cert(pem)
    fp = hashlib.sha256(der).hexdigest()[:16]
    try:
        from cryptography import x509
        from cryptography.x509.oid import NameOID

        parsed = x509.load_der_x509_certificate(der)
        cns = parsed.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
        cn = str(cns[0].value) if cns else "-"
        return f"CN={cn}, notAfter={parsed.not_valid_after_utc:%Y-%m-%d}, sha256={fp}"
    except ImportError:  # cryptography is optional here: the fingerprint alone still identifies it
        return f"sha256={fp}"


class CertWatcher:
    """Reload ``ctx`` when ``cert``/``key`` change on disk. See the module docstring."""

    def __init__(
        self, ctx: ssl.SSLContext, cert: Path, key: Path, interval: float = DEFAULT_RELOAD_INTERVAL
    ) -> None:
        self.ctx = ctx
        self.cert = cert
        self.key = key
        self.interval = interval
        self._loaded: Signature | None = self._safe_signature()
        self._warned: Signature | None = None

    def _safe_signature(self) -> Signature | None:
        try:
            return signature(self.cert, self.key)
        except OSError:
            return None

    def _prepare(self) -> tuple[Signature, str]:
        """Thread-side work: stat, validate the pair in a throwaway context, describe it."""
        sig = signature(self.cert, self.key)
        probe = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        probe.load_cert_chain(self.cert, self.key)  # raises on a bad/mismatched/truncated pair
        return sig, describe_certificate(self.cert)

    async def check_once(self) -> bool:
        """One check. Returns True when the live context was reloaded."""
        try:
            sig = await asyncio.to_thread(signature, self.cert, self.key)
        except OSError as exc:
            await self._failed(None, exc)
            return False
        if sig == self._loaded:
            return False
        try:
            sig, summary = await asyncio.to_thread(self._prepare)
            # Applied on the loop thread: every handshake runs here, so no race with one.
            self.ctx.load_cert_chain(self.cert, self.key)
        except (OSError, ssl.SSLError, ValueError) as exc:
            await self._failed(sig, exc)
            return False
        self._loaded = sig
        self._warned = None
        logger.info("TLS certificate reloaded: %s", summary)
        return True

    async def _failed(self, sig: Signature | None, exc: Exception) -> None:
        if sig is not None and sig == self._warned:
            return  # one WARNING per change; the retry next interval stays quiet
        self._warned = sig
        logger.warning(
            "TLS certificate changed on disk but could not be reloaded (%s: %s); "
            "still serving the previous certificate, will retry",
            type(exc).__name__,
            exc,
        )

    async def run(self) -> None:
        """Forever (until cancelled): check every ``interval`` seconds."""
        while True:
            await asyncio.sleep(self.interval)
            try:
                await self.check_once()
            except Exception as exc:  # noqa: BLE001 - the watcher must outlive any one failure
                logger.warning("TLS certificate watcher error: %s: %s", type(exc).__name__, exc)


def make_cert_watcher(ctx: ssl.SSLContext | None, config: Config) -> CertWatcher | None:
    """The watcher for ``ctx``, or ``None`` when there is no TLS or the interval is 0 (off)."""
    if ctx is None or not config.tls_cert or not config.tls_key or config.tls_reload_interval <= 0:
        return None
    return CertWatcher(ctx, config.tls_cert, config.tls_key, config.tls_reload_interval)
