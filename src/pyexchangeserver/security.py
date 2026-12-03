"""Password hashing.

Argon2id via ``argon2-cffi``. Basic auth verifies a password on every request,
so callers should cache verification results per (user, password) to avoid
re-hashing under EAS Ping re-issue storms (that cache lives at the auth layer,
not here).
"""

from __future__ import annotations

import contextlib
import functools
import logging
import secrets

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

log = logging.getLogger(__name__)

_hasher = PasswordHasher()


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    """True if ``password`` is the one ``password_hash`` was made from.

    A stored hash that cannot be used (empty, not ASCII, not an argon2 hash, or one whose body
    argon2 cannot decode) is a failed login like a wrong password, never an error: a damaged row
    must not turn the caller's request into a server fault. It costs what a wrong
    password costs, ``password`` being checked against :func:`dummy_hash` in its place, so that the
    time does not single the account out. And it is the server's own problem, so it is logged, with
    neither the hash nor the password in the line.
    """
    if password_hash and password_hash.isascii():
        try:
            return _hasher.verify(password_hash, password)
        except VerifyMismatchError:
            return False
        except (VerificationError, InvalidHashError):
            pass  # not decodable: unusable like the rest
    log.warning(
        "a stored password hash is not a usable argon2 hash; the login is refused as for a wrong "
        "password"
    )
    with contextlib.suppress(VerifyMismatchError):
        _hasher.verify(dummy_hash(), password)
    return False


def needs_rehash(password_hash: str) -> bool:
    """True if the hash uses outdated parameters and should be re-hashed."""
    return _hasher.check_needs_rehash(password_hash)


@functools.cache
def dummy_hash() -> str:
    """An argon2 hash of a password nobody knows, made on first use and kept for the process.

    What a login that names no usable account is checked against, so that refusing it takes as long
    as refusing a wrong password and the time does not say which logins exist. It is made by
    :func:`hash_password`, so a check against it costs what a check against a real hash does. The
    web sign-in and the EAS, EWS, Autodiscover and SMTP logins
    (:func:`~pyexchangeserver.eas.auth.authenticate`) share it.
    """
    return hash_password(secrets.token_urlsafe(24))
