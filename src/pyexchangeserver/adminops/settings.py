"""Settings kept in the database under the env file.

``server_setting(key, value, is_secret, ...)``: the key is the env name without ``PYEXCHANGE_``.
:meth:`Config.from_env` looks at the environment first, so **the env file wins** and a box with an
empty table behaves exactly as before; a key set in the environment is read-only here.

:data:`EDITABLE` is the allow-list: only these keys can be written, each a typed field (no raw env
editor, no free-form path or URL). A proposal is validated by building a :class:`Config` from the
overlay it would make: the setting's own ``*_invalid`` record must be clean and
:meth:`Config.web_startup_errors` empty. A :class:`Config` is frozen for the life of the process,
so a stored setting takes effect at the next start; ``__main__`` and the CLI read the overlay with
:func:`load_overlay` before they build the real one.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import (
    ENV_PREFIX,
    Config,
    _parse_bool,
    _parse_ladder,
    _parse_log_level,
    _parse_networks,
    _parse_pos_int,
    _parse_pos_seconds,
)
from ..store.database import read_setting_rows
from ..store.models import ServerSetting
from . import audit
from .audit import CLI, Actor

#: The row that holds the values a restart is about to replace (``settings-revert`` puts them back).
REVERT_KEY = "settings_revert"
MAX_VALUE = 500


class SettingsError(ValueError):
    """A setting that cannot be stored; the message says why."""


@dataclass(frozen=True)
class Editable:
    """One admin-editable setting."""

    key: str
    kind: str  # bool | int | seconds | text | host_port | address | networks | ladder | level
    label: str
    help: str
    secret: bool = False


def _e(key: str, kind: str, label: str, help_text: str, *, secret: bool = False) -> Editable:
    return Editable(key, kind, label, help_text, secret)


_LIST = [
    _e(
        "SMARTHOST",
        "host_port",
        "Outbound smarthost",
        "host or host:port that relays outbound mail",
    ),
    _e("SMARTHOST_USER", "text", "Smarthost user", "the login for the smarthost"),
    _e(
        "SMARTHOST_PASSWORD",
        "text",
        "Smarthost password",
        "write-only once saved",
        secret=True,
    ),
    _e(
        "SMTP_LIMITS", "bool", "SMTP rate limits", "connection and message limits on the SMTP ports"
    ),
    _e("SMTP_MAX_CONNECTIONS", "int", "Connections at once", "per client address"),
    _e("SMTP_CONNECTIONS_PER_MINUTE", "int", "New connections a minute", "per client address"),
    _e("SMTP_MESSAGES_PER_CONNECTION", "int", "Messages per connection", "per session"),
    _e("SMTP_RECIPIENTS_PER_MESSAGE", "int", "Recipients per message", "unauthenticated"),
    _e("SMTP_MESSAGES_PER_HOUR", "int", "Messages an hour", "per client address"),
    _e("SMTP_AUTH_MESSAGES_PER_HOUR", "int", "Messages an hour, signed in", "per account"),
    _e(
        "SMTP_AUTH_RECIPIENTS_PER_MESSAGE",
        "int",
        "Recipients per message, signed in",
        "per account",
    ),
    _e("SMTP_LIMIT_EXEMPT", "networks", "Never limited", "IP addresses or CIDRs, comma-separated"),
    _e("AUTH_LIMIT", "bool", "Sign-in failure limit", "block an address after repeated failures"),
    _e("AUTH_LIMIT_THRESHOLD", "int", "Failures before a block", "number of failed sign-ins"),
    _e("AUTH_LIMIT_WINDOW", "int", "Failure window", "seconds in which failures count"),
    _e("AUTH_LIMIT_BLOCKS", "ladder", "Block lengths", "seconds, comma-separated, rising"),
    _e("GREYLIST", "bool", "Greylisting", "defer first-time senders when rspamd asks"),
    _e("GREYLIST_MIN_WAIT", "seconds", "Greylist minimum wait", "seconds"),
    _e(
        "HELO_FORGERY_REJECT",
        "bool",
        "Refuse forged HELO",
        "a client that claims to be this server",
    ),
    _e("INBOUND_AUTH", "bool", "Check inbound SPF, DKIM, DMARC", "stamp Authentication-Results"),
    _e("LOG_LEVEL", "level", "Log level", "DEBUG, INFO, WARNING, ERROR or CRITICAL"),
    _e(
        "DMARC_REPORT_ADDRESS", "address", "DMARC report mailbox", "the rua= mailbox on this server"
    ),
    _e(
        "ADMIN_ALLOW_IPS",
        "networks",
        "Admin allow-list",
        "IPs or CIDRs that may reach /admin; empty = all",
    ),
]
EDITABLE: dict[str, Editable] = {e.key: e for e in _LIST}

#: Written by a panel action and never typed in a form: the rspamd component's address and its
#: controller password (Anti-spam). They are tracked like the editable settings
#: (pending, snapshot, revert) but cannot be set through :func:`put`.
MANAGED: dict[str, Editable] = {
    "RSPAMD_URL": Editable("RSPAMD_URL", "text", "rspamd address", "where rspamd listens"),
    "RSPAMD_PASSWORD": Editable(
        "RSPAMD_PASSWORD", "text", "rspamd password", "the controller password", secret=True
    ),
}
KNOWN: dict[str, Editable] = {**EDITABLE, **MANAGED}
#: Read at once, not at the next start (the admin gate looks it up per request). Not tracked as
#: pending, not in the revert snapshot and never touched by a revert or a discard: a failed restart
#: must not silently remove the allow-list and open ``/admin`` to everyone.
HOT_KEYS = frozenset({"ADMIN_ALLOW_IPS"})
#: Where the rspamd the helper starts listens: always the loopback address.
RSPAMD_LOOPBACK_URL = "http://127.0.0.1:11333"

#: Settings only the first-run wizard writes: how this box is reached. They are read
#: into the overlay like the editable ones but never listed in the panel and never edited by hand.
WIZARD_KEYS: frozenset[str] = frozenset(
    {
        "DIRECT_TLS",
        "DIRECT_WEB_HOST",
        "WEB_PORT",
        "WEB_ORIGIN",
        "HTTP_HOST",
        "WEB_HOST",
        "TLS_CERT",
        "TLS_KEY",
        "TRUSTED_PROXIES",
        "HELO_NAME",
        "DKIM_DOMAIN",
        "DKIM_SELECTOR",
        "DKIM_KEY_PATH",
        "RSPAMD_URL",
        "RSPAMD_PASSWORD",
    }
)

_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_HOST = re.compile(
    r"^[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$"
)
_ADDRESS = re.compile(r"^[^@\s<>\",;]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")


def env_locked(key: str) -> bool:
    """True when the environment sets ``key``: the env file wins, the panel shows it read-only."""
    return (ENV_PREFIX + key) in os.environ


def normalize(setting: Editable, raw: str) -> str:
    """The stored form of ``raw`` for ``setting``, or :class:`SettingsError`."""
    value = raw.strip()
    if _CONTROL.search(value):
        raise SettingsError(f"{setting.label}: control characters are not allowed")
    if len(value) > MAX_VALUE:
        raise SettingsError(f"{setting.label}: too long")
    kind = setting.kind
    if kind == "bool":
        flag, ok = _parse_bool(value, False)
        if not ok:
            raise SettingsError(f"{setting.label}: expected on or off")
        return "1" if flag else "0"
    if kind == "int":
        number, ok = _parse_pos_int(value, 0)
        if not ok:
            raise SettingsError(f"{setting.label}: expected a whole number above zero")
        return str(number)
    if kind == "seconds":
        seconds, ok = _parse_pos_seconds(value, 0.0)
        if not ok:
            raise SettingsError(f"{setting.label}: expected a number of seconds above zero")
        return value
    if kind == "host_port":
        host, _, port = value.partition(":")
        if not _HOST.match(host) or (port and not (port.isdigit() and 0 < int(port) < 65536)):
            raise SettingsError(f"{setting.label}: expected host or host:port")
        return value
    if kind == "address":
        if not _ADDRESS.match(value):
            raise SettingsError(f"{setting.label}: expected an email address")
        return value.lower()
    if kind == "networks":
        nets, ignored = _parse_networks(value)
        if ignored:
            raise SettingsError(f"{setting.label}: not an IP address or CIDR: {', '.join(ignored)}")
        return ",".join(nets)
    if kind == "ladder":
        _ladder, ok = _parse_ladder(value, (1,))
        if not ok:
            raise SettingsError(f"{setting.label}: expected rising whole numbers, comma-separated")
        return value
    if kind == "level":
        name, ok = _parse_log_level(value)
        if not ok:
            raise SettingsError(f"{setting.label}: not a log level")
        return name
    return value  # text


def invalid_names(config: Config) -> set[str]:
    """The setting names (without the prefix) a built :class:`Config` recorded as unusable."""
    bad: set[str] = set()
    for group in (
        config.auth_limit_invalid,
        config.hardening_invalid,
        config.rspamd_invalid,
        config.web_invalid,
        config.header_limits_invalid,
    ):
        bad.update(group)
    if config.log_level_invalid is not None:
        bad.add("LOG_LEVEL")
    if config.admin_allow_ips_ignored:
        bad.add("ADMIN_ALLOW_IPS")
    if config.smtp_limit_exempt_ignored:
        bad.add("SMTP_LIMIT_EXEMPT")
    return bad


def validate_overlay(overlay: Mapping[str, str]) -> list[str]:
    """Build a :class:`Config` from the overlay: the messages of what is unusable (empty = fine)."""
    config = Config.from_env(overlay)
    errors = [
        f"{EDITABLE[name].label if name in EDITABLE else name} is not usable"
        for name in sorted(invalid_names(config) & set(overlay))
    ]
    errors.extend(config.web_startup_errors())
    errors.extend(config.listener_startup_errors())
    return errors


def read_overlay(session: Session) -> dict[str, str]:
    """The stored settings that can be edited, by key (anything else in the table is ignored)."""
    rows = session.scalars(select(ServerSetting)).all()
    return {r.key: r.value for r in rows if r.key in EDITABLE or r.key in WIZARD_KEYS}


def load_overlay(database_url: str) -> dict[str, str]:
    """The overlay for ``database_url``, read before the real :class:`Config` exists.

    Nothing is created or written: a database file that is not there yet, or has no
    ``server_setting`` table yet (before the first start of this release), gives ``{}``.
    """
    rows = read_setting_rows(database_url)
    return {k: v for k, v in rows if k in EDITABLE or k in WIZARD_KEYS}


def config_from_database(bootstrap: Config) -> Config:
    """The real configuration: ``bootstrap`` (environment only) plus the stored overlay."""
    overlay = load_overlay(bootstrap.database_url)
    return Config.from_env(overlay) if overlay else bootstrap


def put(
    session: Session, key: str, raw: str, *, actor: Actor = CLI, check: bool = True
) -> str | None:
    """Store a setting (an empty ``raw`` removes it). Returns the stored value, ``None`` if removed.

    Refused for a key outside :data:`EDITABLE` or one the environment sets, and (``check``) when
    the proposal does not build a clean :class:`Config`. Writes an audit row; a secret's value is
    never in it.
    """
    setting = EDITABLE.get(key)
    if setting is None:
        raise SettingsError(f"{key} is not an editable setting")
    if env_locked(key):
        raise SettingsError(f"{setting.label} is set in the env file and cannot be changed here")
    if not raw.strip():
        remove(session, key, actor=actor)
        return None
    value = normalize(setting, raw)
    proposal = read_overlay(session)
    proposal[key] = value
    if check:
        errors = validate_overlay(proposal)
        if errors:
            raise SettingsError("; ".join(errors))
    row = session.get(ServerSetting, key)
    old = None if row is None else row.value
    if row is None:
        row = ServerSetting(key=key)
        session.add(row)
    row.value = value
    row.is_secret = setting.secret
    row.updated_at = datetime.now(UTC)
    row.updated_by = actor.address
    detail: dict[str, object] = {"setting": key, "secret": setting.secret}
    if not setting.secret:
        detail.update(old=old, new=value)
    audit.record(
        session,
        action="settings-set",
        actor=actor.address,
        actor_id=actor.id,
        ip=actor.ip,
        target=key,
        detail=detail,
    )
    return value


def put_managed(session: Session, key: str, value: str | None, *, actor: Actor = CLI) -> None:
    """Store (or, with ``None``, drop) one of :data:`MANAGED`. Refused when the environment sets
    the key. The audit row names the key and never the value of a secret."""
    setting = MANAGED.get(key)
    if setting is None:
        raise SettingsError(f"{key} is not a managed setting")
    if env_locked(key):
        raise SettingsError(f"{setting.label} is set in the env file and cannot be changed here")
    row = session.get(ServerSetting, key)
    old = None if row is None else row.value
    detail: dict[str, object] = {"setting": key, "secret": setting.secret}
    if value is None:
        if row is None:
            return
        session.delete(row)
        session.flush()
        action = "settings-clear"
        if not setting.secret:
            detail["old"] = old
    else:
        if _CONTROL.search(value) or len(value) > MAX_VALUE:
            raise SettingsError(f"{setting.label}: not a usable value")
        if row is None:
            row = ServerSetting(key=key)
            session.add(row)
        row.value = value
        row.is_secret = setting.secret
        row.updated_at = datetime.now(UTC)
        row.updated_by = actor.address
        action = "settings-set"
        if not setting.secret:
            detail.update(old=old, new=value)
    audit.record(
        session,
        action=action,
        actor=actor.address,
        actor_id=actor.id,
        ip=actor.ip,
        target=key,
        detail=detail,
    )


def remove(session: Session, key: str, *, actor: Actor = CLI) -> bool:
    """Drop a stored setting (back to the default). ``True`` when there was one."""
    if key not in EDITABLE:
        raise SettingsError(f"{key} is not an editable setting")
    row = session.get(ServerSetting, key)
    if row is None:
        return False
    secret = row.is_secret
    old = row.value
    session.delete(row)
    session.flush()
    detail: dict[str, object] = {"setting": key, "secret": secret}
    if not secret:
        detail["old"] = old
    audit.record(
        session,
        action="settings-clear",
        actor=actor.address,
        actor_id=actor.id,
        ip=actor.ip,
        target=key,
        detail=detail,
    )
    return True


@dataclass(frozen=True)
class Pending:
    """One stored setting that the running process does not use yet. ``running`` and ``stored``
    are ``None`` for "not set". Values are in here for the panel to compare; a secret's are never
    shown."""

    key: str
    running: str | None
    stored: str | None


def in_force(config: Config) -> dict[str, str]:
    """The editable settings the running process was started with (from its overlay)."""
    return {k: v for k, v in config.overlay_in_force if k in KNOWN and k not in HOT_KEYS}


def pending_changes(session: Session, config: Config) -> list[Pending]:
    """The stored settings that differ from the ones in force: what an apply would change. A key
    the environment sets is not here (the env file wins, so nothing stored can change it)."""
    stored = {k: v for k, v in read_overlay(session).items() if k in KNOWN and k not in HOT_KEYS}
    running = in_force(config)
    return [
        Pending(key, running.get(key), stored.get(key))
        for key in KNOWN
        if not env_locked(key) and stored.get(key) != running.get(key)
    ]


def discard_pending(session: Session, config: Config, *, actor: Actor = CLI) -> list[str]:
    """Put the stored settings back to the ones in force. The names of the keys changed."""
    changed: list[str] = []
    running = in_force(config)
    for item in pending_changes(session, config):
        row = session.get(ServerSetting, item.key)
        if item.key in running:
            if row is None:
                row = ServerSetting(key=item.key)
                session.add(row)
            row.value = running[item.key]
            row.is_secret = KNOWN[item.key].secret
            row.updated_at = datetime.now(UTC)
            row.updated_by = actor.address
        elif row is not None:
            session.delete(row)
        changed.append(item.key)
    session.flush()
    if changed:
        audit.record(
            session,
            action="settings-discard",
            actor=actor.address,
            actor_id=actor.id,
            ip=actor.ip,
            detail={"settings": sorted(changed)},
        )
    return changed


def snapshot_for_revert(session: Session, values: Mapping[str, str] | None = None) -> None:
    """Keep the values now in force in row ``settings_revert`` before a restart replaces them.

    ``values`` are the ones the running process uses (:func:`in_force`); with none given the
    stored ones are kept, which is right only when nothing is pending."""
    kept = dict(values) if values is not None else read_overlay(session)
    snapshot = json.dumps({k: v for k, v in kept.items() if k not in HOT_KEYS}, sort_keys=True)
    row = session.get(ServerSetting, REVERT_KEY)
    if row is None:
        row = ServerSetting(key=REVERT_KEY)
        session.add(row)
    row.value = snapshot
    row.is_secret = True  # it may hold the smarthost password
    row.updated_at = datetime.now(UTC)
    row.updated_by = "snapshot"


def revert(session: Session, *, actor: Actor = CLI) -> bool:
    """Put the settings back as ``snapshot_for_revert`` kept them. ``False`` with no snapshot."""
    snap = session.get(ServerSetting, REVERT_KEY)
    if snap is None:
        return False
    try:
        old = {k: v for k, v in json.loads(snap.value).items() if k in KNOWN and k not in HOT_KEYS}
    except (ValueError, AttributeError):
        old = {}
    for row in session.scalars(select(ServerSetting)).all():
        if row.key in KNOWN and row.key not in HOT_KEYS and row.key not in old:
            session.delete(row)
    for key, value in old.items():
        row = session.get(ServerSetting, key)
        if row is None:
            row = ServerSetting(key=key)
            session.add(row)
        row.value = str(value)
        row.is_secret = KNOWN[key].secret
        row.updated_at = datetime.now(UTC)
        row.updated_by = actor.address
    session.delete(snap)
    session.flush()
    audit.record(
        session,
        action="settings-revert",
        actor=actor.address,
        actor_id=actor.id,
        ip=actor.ip,
        detail={"settings": sorted(old)},
    )
    return True


def allow_list_clear(session: Session, *, actor: Actor = CLI) -> bool:
    """Remove the admin IP allow-list (root's way back in when it locks the admins out)."""
    return remove(session, "ADMIN_ALLOW_IPS", actor=actor)


def client_allowed(config: Config, client_ip: str) -> bool:
    """Whether ``client_ip`` may reach /admin under the allow-list (empty = everyone)."""
    if not config.admin_allow_ips:
        return True
    try:
        address = ipaddress.ip_address(client_ip)
    except ValueError:
        return False
    return any(address in ipaddress.ip_network(net) for net in config.admin_allow_ips)
