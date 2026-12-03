"""The one-time setup token: 32 random bytes, stored only as a hash, valid for one hour and for one
session (:func:`redeem` deletes it).

The hash and the expiry live in ``server_setting`` so that ``pyexchange-admin setup-url`` (another
process) can mint a new one while the server runs; minting replaces the old one. Compared in
constant time. The token itself is shown once to whoever mints it and is never logged by this
module.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from typing import Any, cast

from sqlalchemy import delete
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session, sessionmaker

from ..store import session_scope
from ..store.models import ServerSetting
from . import state

LIFETIME_SECONDS = 3600


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8", "replace")).hexdigest()


def mint(factory: sessionmaker[Session], *, now: float | None = None) -> str:
    """A new token (the old one stops working)."""
    token = secrets.token_urlsafe(32)
    expires = int((time.time() if now is None else now) + LIFETIME_SECONDS)
    with session_scope(factory) as session:
        state.put(session, state.TOKEN, f"{_hash(token)}:{expires}", secret=True)
    return token


def check(factory: sessionmaker[Session], presented: str, *, now: float | None = None) -> bool:
    """True when ``presented`` is the current token and it has not expired."""
    with session_scope(factory) as session:
        stored = state.get(session, state.TOKEN)
    if not stored or ":" not in stored:
        return False
    digest, _, expires = stored.partition(":")
    ok = hmac.compare_digest(_hash(presented[:256]).encode(), digest.encode())
    try:
        alive = (time.time() if now is None else now) < int(expires)
    except ValueError:
        alive = False
    return ok and alive


def redeem(factory: sessionmaker[Session], presented: str, *, now: float | None = None) -> bool:
    """:func:`check`, and when it holds, spend the token: the row is deleted in the same
    transaction by a conditional ``DELETE``, so of two tries with the same token one wins
    """
    with session_scope(factory) as session:
        stored = state.get(session, state.TOKEN)
        if not stored or ":" not in stored:
            return False
        digest, _, expires = stored.partition(":")
        same = hmac.compare_digest(_hash(presented[:256]).encode(), digest.encode())
        try:
            alive = (time.time() if now is None else now) < int(expires)
        except ValueError:
            alive = False
        if not (same and alive):
            return False
        spent = cast(
            "CursorResult[Any]",
            session.execute(
                delete(ServerSetting).where(
                    ServerSetting.key == state.TOKEN, ServerSetting.value == stored
                )
            ),
        )
        return spent.rowcount == 1
