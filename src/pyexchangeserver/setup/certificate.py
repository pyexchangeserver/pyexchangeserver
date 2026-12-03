"""The self-signed certificate of the setup port, made once under the state directory."""

from __future__ import annotations

import ipaddress
import socket
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from ..adminops.acme import write_atomic

VALID_DAYS = 365


@dataclass(frozen=True)
class SetupCertificate:
    cert_path: Path
    key_path: Path
    fingerprint: str  # SHA-256 of the DER certificate, colon-separated upper-case hex


def fingerprint_of(pem: bytes) -> str:
    cert = x509.load_pem_x509_certificate(pem)
    digest = cert.fingerprint(hashes.SHA256()).hex().upper()
    return ":".join(digest[i : i + 2] for i in range(0, len(digest), 2))


def _make(names: list[str], addresses: list[str]) -> tuple[bytes, bytes]:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "pyexchange setup")])
    now = datetime.now(UTC)
    sans: list[x509.GeneralName] = [x509.DNSName(n) for n in names]
    for text in addresses:
        try:
            sans.append(x509.IPAddress(ipaddress.ip_address(text)))
        except ValueError:
            continue
    builder = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=VALID_DAYS))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.SubjectAlternativeName(sans), critical=False)
    )
    cert = builder.sign(key, hashes.SHA256())
    return (
        cert.public_bytes(serialization.Encoding.PEM),
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ),
    )


def ensure_setup_certificate(
    state_dir: Path, addresses: list[str] | None = None
) -> SetupCertificate:
    """The certificate under ``<state_dir>/setup/``: read when it is there and still valid for a
    week, made (and kept) otherwise. The key is mode 0600 in a 0700 directory."""
    directory = state_dir / "setup"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    cert_path, key_path = directory / "setup-cert.pem", directory / "setup-key.pem"
    try:
        pem = cert_path.read_bytes()
        cert = x509.load_pem_x509_certificate(pem)
        if key_path.is_file() and cert.not_valid_after_utc - datetime.now(UTC) > timedelta(days=7):
            return SetupCertificate(cert_path, key_path, fingerprint_of(pem))
    except (FileNotFoundError, ValueError):
        pass
    pem, key_pem = _make(["localhost", socket.gethostname()], addresses or [])
    write_atomic(key_path, key_pem, 0o600)
    write_atomic(cert_path, pem, 0o644)
    return SetupCertificate(cert_path, key_path, fingerprint_of(pem))
