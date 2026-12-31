"""Internationalised mail addresses (RFC 6531): one place that says how they are spelled.

An address may have a non-ASCII local part (``Jörg@bücher.example``) and an internationalised
domain (``пример.test``). The server keeps **domains in their A-label form** (the ASCII ``xn--``
spelling, lower case; IDNA 2008 through the ``idna`` package that the lock already holds for yarl,
the standard library's IDNA 2003 codec when it is missing), because everything that reads a
domain as a name (DNS, SPF, DKIM ``d=``, the ``mail_domain`` table, the greylist key) takes ASCII.
A **local part is kept as given** (UTF-8, RFC 6531 section 3.3), and is compared with ASCII
letters folded only, which is the fold SQLite's ``lower()`` makes in the database: the same
function on both sides, so that a lookup agrees with what is stored.

:func:`fold_address` is the key a lookup compares; :func:`canonical_address` is the spelling that
is stored (domain as A-label, local part untouched except for trimming).
"""

from __future__ import annotations

import importlib
from typing import Any

try:  # IDNA 2008: the `idna` package is in the lock (aiohttp's yarl needs it)
    _IDNA: Any = importlib.import_module("idna")
except ImportError:  # pragma: no cover - the standard library's codec (IDNA 2003) then
    _IDNA = None

#: ASCII letters only: the fold of SQLite's ``lower()``, which leaves every other character alone.
_ASCII_LOWER = {ord(c): ord(c) + 32 for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"}


def ascii_lower(text: str) -> str:
    """``text`` with the ASCII capitals lowered and nothing else touched."""
    return text.translate(_ASCII_LOWER)


def domain_a_label(domain: str) -> str:
    """The A-label spelling of ``domain``: lower case, the trailing dot removed, each non-ASCII
    label converted. An all-ASCII domain is returned lower-cased as it is (so ``XN--...`` and
    ``xn--...`` agree). Raises ``ValueError`` for a name no label conversion accepts."""
    text = domain.strip().rstrip(".")
    if text.isascii():
        return text.lower()
    labels: list[str] = []
    for label in text.split("."):
        if label.isascii():
            labels.append(label.lower())
            continue
        try:
            if _IDNA is not None:
                labels.append(_IDNA.encode(label.lower()).decode("ascii"))
            else:
                labels.append(label.lower().encode("idna").decode("ascii"))
        except (UnicodeError, IndexError) as exc:  # (``idna.IDNAError`` is a UnicodeError)
            raise ValueError(f"not a valid internationalised domain: {domain!r}") from exc
    return ".".join(labels)


def domain_u_label(domain: str) -> str:
    """The U-label (Unicode) spelling of ``domain``, for display; the input unchanged when it
    holds no ``xn--`` label or cannot be converted back."""
    if "xn--" not in domain.lower():
        return domain
    try:
        if _IDNA is not None:
            return str(_IDNA.decode(domain.lower().encode("ascii")))
        return domain.lower().encode("ascii").decode("idna")
    except (UnicodeError, ValueError):
        return domain


def split_address(address: str) -> tuple[str, str]:
    """``(local part, domain)`` at the last ``@``; the domain is ``""`` when there is none."""
    local, at, domain = address.rpartition("@")
    return (local, domain) if at else (address, "")


def is_address(text: str) -> bool:
    """Whether ``text`` has the shape of a mail address: something on both sides of its last ``@``,
    and no blank but in a local part that is quoted. Whether mail gets there is for the mail systems
    to say (``root@localhost`` is one). What was typed for a person who has no address yet, "Ben
    Moor" or "ben@", is none."""
    local, domain = split_address(text.strip())
    quoted = len(local) > 2 and local.startswith('"') and local.endswith('"')
    blank = any(c.isspace() for c in (domain if quoted else local + domain))
    return bool(local and domain) and not blank


def canonical_address(address: str) -> str:
    """``address`` in the spelling that is stored: trimmed, the domain as its lower-case A-label,
    the local part as given. An address with no ``@`` is returned trimmed.

    Raises ``ValueError`` when the domain cannot be converted."""
    text = address.strip()
    local, domain = split_address(text)
    if not domain:
        return text
    return f"{local}@{domain_a_label(domain)}"


def fold_address(address: str) -> str:
    """The key an address is compared by: :func:`canonical_address` with the ASCII capitals of
    the local part lowered too. A domain that cannot be converted is lowered as it is, so that a
    lookup of it simply finds nothing."""
    text = address.strip().rstrip(".")
    local, domain = split_address(text)
    if not domain:
        return ascii_lower(text)
    try:
        domain = domain_a_label(domain)
    except ValueError:
        domain = ascii_lower(domain)
    return f"{ascii_lower(local)}@{domain}"


def needs_smtputf8(*addresses: str) -> bool:
    """Whether an envelope with these addresses can only travel with the SMTPUTF8 extension: a
    non-ASCII local part. (A domain that is only internationalised goes as its A-label.)"""
    return any(not split_address(a)[0].isascii() for a in addresses)


def wire_address(address: str) -> str:
    """``address`` as it is written into MAIL FROM / RCPT TO: the local part as given, the domain
    as its A-label (valid with and without SMTPUTF8, RFC 6531 section 3.3). An address whose
    domain cannot be converted is returned as it is."""
    local, domain = split_address(address)
    if not domain:
        return address
    try:
        return f"{local}@{domain_a_label(domain)}"
    except ValueError:
        return address
