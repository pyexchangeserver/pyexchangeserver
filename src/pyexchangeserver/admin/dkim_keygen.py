"""``pyexchange-admin dkim-keygen``: a new DKIM signing key for one mail domain.

Writes a fresh RSA-2048 private key (PEM, mode 0600, created exclusively so an existing key is
never overwritten) and returns the DNS TXT record that publishes its public half. The private key
is never printed.
"""

from __future__ import annotations

import base64
import os
import re
from dataclasses import dataclass
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from ..mailaddr import domain_a_label

#: A DNS TXT string holds at most 255 octets ([RFC 1035] 3.3.14); longer values are several strings.
TXT_STRING_LIMIT = 255

_LABEL = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")


class KeygenError(ValueError):
    """The domain / selector is not usable, or the key file already exists."""


@dataclass(frozen=True, slots=True)
class GeneratedKey:
    domain: str
    selector: str
    path: Path
    #: owner name of the TXT record, e.g. ``mail._domainkey.example.com``
    txt_name: str
    #: the whole TXT value (``v=DKIM1; k=rsa; p=...``)
    txt_value: str

    @property
    def txt_strings(self) -> list[str]:
        """The value cut into DNS strings of at most :data:`TXT_STRING_LIMIT` characters."""
        value = self.txt_value
        return [value[i : i + TXT_STRING_LIMIT] for i in range(0, len(value), TXT_STRING_LIMIT)]


def normalize_domain(domain: str) -> str:
    cleaned = domain.strip().lower().rstrip(".")
    if not cleaned.isascii():  # an internationalised name is kept as its A-label
        try:
            cleaned = domain_a_label(cleaned)
        except ValueError:
            raise KeygenError(f"not a domain name: {domain!r}") from None
    labels = cleaned.split(".")
    if len(labels) < 2 or not all(_LABEL.match(label) for label in labels):
        raise KeygenError(f"not a domain name: {domain!r}")
    return cleaned


def normalize_selector(selector: str) -> str:
    cleaned = selector.strip().lower()
    if not all(_LABEL.match(label) for label in cleaned.split(".")):
        raise KeygenError(f"not a usable selector: {selector!r}")
    return cleaned


def public_txt_value(private_pem: bytes) -> str:
    """The ``v=DKIM1; k=rsa; p=...`` TXT value for the public half of ``private_pem``."""
    key = serialization.load_pem_private_key(private_pem, password=None)
    der = key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return "v=DKIM1; k=rsa; p=" + base64.b64encode(der).decode("ascii")


def generate_key(domain: str, selector: str, directory: Path) -> GeneratedKey:
    """Create ``<directory>/<domain>.<selector>.pem`` (0600) and describe its DNS record.

    Raises :class:`KeygenError` for a bad domain / selector or when the file already exists.
    """
    domain = normalize_domain(domain)
    selector = normalize_selector(selector)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = directory / f"{domain}.{selector}.pem"
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    )
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise KeygenError(f"{path} already exists; refusing to overwrite a DKIM key") from None
    with os.fdopen(fd, "wb") as handle:
        handle.write(pem)
    os.chmod(path, 0o600)  # the umask cannot loosen it, but be explicit
    return GeneratedKey(
        domain=domain,
        selector=selector,
        path=path,
        txt_name=f"{selector}._domainkey.{domain}",
        txt_value=public_txt_value(pem),
    )
