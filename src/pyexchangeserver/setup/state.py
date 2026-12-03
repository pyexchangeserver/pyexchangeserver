"""What the wizard keeps in ``server_setting`` (so that it resumes) and the setup-mode test.

Every key starts with ``setup_`` (the overlay of :mod:`pyexchangeserver.adminops.settings` ignores
them) except the settings the wizard decides for the real server, which are
:data:`~pyexchangeserver.adminops.settings.WIZARD_KEYS`.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from ..adminops import audit
from ..adminops.audit import Actor
from ..adminops.settings import WIZARD_KEYS, validate_overlay
from ..config import Config
from ..store import session_scope
from ..store.models import ServerSetting, User

COMPLETE = "setup_complete"
TOKEN = "setup_token"
#: Written by setup mode alone, when it starts on an empty database; it lets a restarted setup
#: resume after the account exists. A database with users and no marker can never enter setup.
MARKER = "setup_in_progress"
ACTOR = Actor(address="setup")

#: The wizard's steps in order; each is saved as ``setup_<name>`` when done.
STEPS = ("preflight", "domain", "dns", "tls", "account", "twostep", "components")


class SetupError(ValueError):
    """A step cannot be saved; the message is plain words for the page."""


def get(session: Session, key: str) -> str | None:
    row = session.get(ServerSetting, key)
    return None if row is None else row.value


def put(session: Session, key: str, value: str, *, secret: bool = False) -> None:
    row = session.get(ServerSetting, key)
    if row is None:
        row = ServerSetting(key=key)
        session.add(row)
    row.value = value
    row.is_secret = secret
    row.updated_at = datetime.now(UTC)
    row.updated_by = ACTOR.address


def delete(session: Session, key: str) -> None:
    row = session.get(ServerSetting, key)
    if row is not None:
        session.delete(row)


def get_json(session: Session, key: str) -> dict[str, Any]:
    raw = get(session, key)
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def put_json(session: Session, key: str, value: dict[str, Any]) -> None:
    put(session, key, json.dumps(value, sort_keys=True))


def is_complete(session: Session) -> bool:
    return bool(get(session, COMPLETE))


def has_users(session: Session) -> bool:
    return bool(session.scalar(select(func.count()).select_from(User)))


def done_steps(session: Session) -> list[str]:
    return [s for s in STEPS if get(session, f"setup_{s}")]


def mark_done(session: Session, step: str, data: dict[str, Any] | None = None) -> None:
    put_json(session, f"setup_{step}", {"done": True, **(data or {})})
    audit.record(session, action="setup-step", actor=ACTOR.address, target=step)


def step_data(session: Session, step: str) -> dict[str, Any]:
    return get_json(session, f"setup_{step}")


def next_step(session: Session) -> str:
    done = set(done_steps(session))
    for s in STEPS:
        if s not in done:
            return s
    return "finish"


def setup_wanted(config: Config, factory: sessionmaker[Session]) -> bool:
    """Setup mode: the port is set, the wizard has not finished, and the database either has no
    users or carries the marker that setup mode itself wrote.

    With ``PYEXCHANGE_SETUP_PORT`` unset this is False without looking at the database, so the
    live box, and every test without that line, can never enter it. A database with users and no
    marker (the live box) never enters it either.
    """
    if config.setup_port is None:
        return False
    with session_scope(factory) as session:
        if is_complete(session):
            return False
        return not has_users(session) or get(session, MARKER) is not None


def claim(session: Session) -> None:
    """Called when setup mode starts: on an empty database leave the marker, so that a crash after
    the account step still resumes. A database that already has users is left alone."""
    if not has_users(session) and get(session, MARKER) is None:
        put(session, MARKER, "1")


def write_server_settings(session: Session, values: dict[str, str]) -> None:
    """Store the settings the wizard decides for the real server; refuses a set that does not
    build a clean :class:`Config` (so the server cannot be left unable to start)."""
    unknown = set(values) - WIZARD_KEYS
    if unknown:
        raise SetupError(f"not a setting the wizard writes: {', '.join(sorted(unknown))}")
    proposal: dict[str, str] = {}
    for row in session.scalars(select(ServerSetting)):
        if row.key in WIZARD_KEYS:
            proposal[row.key] = row.value
    proposal.update(values)
    errors = validate_overlay(proposal)
    if errors:
        raise SetupError("; ".join(errors))
    for key, value in values.items():
        put(session, key, value, secret=key == "RSPAMD_PASSWORD")
    audit.record(
        session,
        action="settings-set",
        actor=ACTOR.address,
        target="setup",
        detail={"settings": sorted(values)},
    )
