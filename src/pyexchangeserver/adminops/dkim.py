"""The DKIM signers of the outbound relay, in a registry that follows `mail_domain`.

:class:`DkimRegistry` builds one signer per ``mail_domain`` row that has a key, with the primary
domain's key as the default for any other From domain (what ``__main__._dkim_signer`` does from the
environment). :attr:`DkimRegistry.signer` is one stable object the relay keeps; :meth:`reload`
swaps what it signs with, atomically, so a key made or switched on a page takes effect on the next
message with no restart. Graceful as before: an unreadable or unusable key logs a warning and that
domain falls back to the primary key (or goes unsigned).

The functions below change rows and key files; they flush but never commit and never reload: the
caller commits, then calls :meth:`DkimRegistry.reload`.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from ..admin.dkim_keygen import (
    GeneratedKey,
    KeygenError,
    generate_key,
    normalize_selector,
    public_txt_value,
)
from ..admin.dkim_keygen import normalize_domain as validate_domain_name
from ..config import Config
from ..smtp.outbound import DkimSigner, make_dkim_signer, make_domain_dkim_signer
from ..store.database import session_scope
from ..store.models import MailDomain
from .domains import normalize_domain

__all__ = [  # (what pages import from here: the web may not import admin/ itself)
    "ACTIVE",
    "DkimError",
    "DkimRegistry",
    "KeygenError",
    "cancel_rotation",
    "complete_rotation",
    "drop_domain_key",
    "load_signer",
    "make_domain_key",
    "validate_domain_name",
    "normalize_selector",
    "public_txt_value",
    "reload_active",
    "rows_as_mapping",
    "stage_rotation",
    "staged_txt_value",
]

# Warnings keep the logger the relay's start-up code used, so they reach the journal as before.
log = logging.getLogger("pyexchangeserver")


#: The registry the running server signs with, set by ``__main__`` so a page that changes a key can
#: make it live (:func:`reload_active`). ``None`` outside a running server (the CLI, a test).
ACTIVE: DkimRegistry | None = None


def reload_active() -> tuple[str, ...] | None:
    """Reload the running server's signers; ``None`` when there is no registry to reload."""
    registry = ACTIVE
    return registry.reload() if registry is not None else None


class DkimError(ValueError):
    """The requested key change is not allowed (no such domain, a key already there, ...)."""


def load_signer(domain: str, selector: str, key_path: Path) -> DkimSigner | None:
    """One domain's signer, or ``None`` (with a WARNING) when its key is missing, unreadable or
    unparseable. Never raises: a config error must not abort startup."""
    try:
        key = key_path.read_bytes()
    except OSError as exc:
        log.warning(
            "DKIM key %s for %s unreadable (%s); that domain is not signed with its own key.",
            key_path,
            domain,
            exc,
        )
        return None
    signer = make_dkim_signer(domain, selector, key)
    try:
        # Probe-sign now so an unparseable key degrades at load, not at send time (the relay
        # would otherwise retry a signing error forever).
        signer(b"From: probe@" + domain.encode() + b"\r\n\r\nprobe\r\n")
    except Exception as exc:  # noqa: BLE001 - dkimpy raises library-specific errors
        log.warning(
            "DKIM key %s for %s unusable (%s); that domain is not signed with its own key.",
            key_path,
            domain,
            exc,
        )
        return None
    return signer


class _LiveSigner:
    """The stable signer the relay holds: delegates to whatever the registry last built."""

    def __init__(self) -> None:
        self._current: DkimSigner | None = None

    def set(self, signer: DkimSigner | None) -> None:
        self._current = signer  # one attribute store: atomic

    def __call__(self, mime: bytes) -> bytes:
        current = self._current
        return current(mime) if current is not None else mime

    def sign_stream(self, stream: object) -> bytes | None:
        current = self._current
        if current is None:
            return b""  # no key: relayed unsigned, as with no signer at all
        sign_stream = getattr(current, "sign_stream", None)
        return sign_stream(stream) if sign_stream is not None else None


class DkimRegistry:
    def __init__(self, factory: sessionmaker[Session], config: Config | None = None) -> None:
        self._factory = factory
        self._config = config
        self._live = _LiveSigner()
        self.identities: tuple[str, ...] = ()

    @property
    def signer(self) -> DkimSigner:
        """The signer to hand the relay; it follows :meth:`reload`."""
        return self._live

    def reload(self) -> tuple[str, ...]:
        """Rebuild the signers from the rows and swap them in. Returns ``domain/selector`` names."""
        with session_scope(self._factory) as session:
            rows = [
                (r.name, r.selector, r.key_path, r.is_primary)
                for r in session.scalars(select(MailDomain).order_by(MailDomain.id))
            ]
        signers: dict[str, DkimSigner] = {}
        identities: list[str] = []
        default: DkimSigner | None = None
        for name, selector, key_path, is_primary in rows:
            if not (selector and key_path):
                continue
            signer = load_signer(name, selector, Path(key_path))
            if signer is None:
                continue
            signers[name] = signer
            if is_primary:
                default = signer
                identities.append(f"{name}/{selector} (primary)")
            else:
                identities.append(f"{name}/{selector}")
        config = self._config
        if (
            default is None
            and config is not None
            and config.dkim_domain
            and config.dkim_selector
            and config.dkim_key_path
            and not any(r[3] for r in rows)
        ):
            # No primary row at all (not the case after sync_from_config): the env key still works.
            default = load_signer(config.dkim_domain, config.dkim_selector, config.dkim_key_path)
        log.info("DKIM signing: %s", ", ".join(identities) if identities else "off")
        self.identities = tuple(identities)
        if not signers and default is None:
            self._live.set(None)
        elif not signers:
            self._live.set(default)
        else:
            self._live.set(make_domain_dkim_signer(signers, default))
        return self.identities


def _row(session: Session, domain: str) -> MailDomain:
    row = session.scalar(select(MailDomain).where(MailDomain.name == normalize_domain(domain)))
    if row is None:
        raise DkimError(f"no such mail domain: {domain!r}")
    return row


def make_domain_key(session: Session, domain: str, selector: str, directory: Path) -> GeneratedKey:
    """Make the first key of a domain that has none, and record it. Refused when it has one."""
    row = _row(session, domain)
    if row.selector or row.key_path:
        raise DkimError(f"{row.name} already has a key; stage a rotation instead")
    try:
        key = generate_key(row.name, selector, directory)
    except KeygenError as exc:
        raise DkimError(str(exc)) from exc
    row.selector, row.key_path = key.selector, str(key.path)
    session.flush()
    return key


def stage_rotation(
    session: Session, domain: str, next_selector: str, directory: Path
) -> GeneratedKey:
    """Make a key under a new selector and record it as next (``next_selector``, ``next_key_path``).
    Signing continues with the current key until :func:`complete_rotation`."""
    row = _row(session, domain)
    if not (row.selector and row.key_path):
        raise DkimError(f"{row.name} has no key to rotate; make one")
    if row.next_selector:
        raise DkimError(f"{row.name} already has a rotation staged ({row.next_selector})")
    try:
        selector = normalize_selector(next_selector)
        if selector == row.selector:
            raise DkimError(f"the new selector must differ from the current one ({row.selector})")
        key = generate_key(row.name, selector, directory)
    except KeygenError as exc:
        raise DkimError(str(exc)) from exc
    row.next_selector, row.next_key_path = key.selector, str(key.path)
    session.flush()
    return key


def cancel_rotation(session: Session, domain: str, directory: Path | None = None) -> str:
    """Give up a staged rotation: forget the next key and remove its file when it is under
    ``directory``. Signing is untouched. Returns the next selector that was dropped."""
    row = _row(session, domain)
    if not (row.next_selector and row.next_key_path):
        raise DkimError(f"{row.name} has no rotation staged")
    dropped, path = row.next_selector, row.next_key_path
    row.next_selector, row.next_key_path = "", ""
    session.flush()
    if directory is not None and Path(path).parent.resolve() == directory.resolve():
        Path(path).unlink(missing_ok=True)
    return dropped


def staged_txt_value(session: Session, domain: str) -> str:
    """The TXT value of the staged key, to publish before :func:`complete_rotation`."""
    row = _row(session, domain)
    if not (row.next_selector and row.next_key_path):
        raise DkimError(f"{row.name} has no rotation staged")
    return public_txt_value(Path(row.next_key_path).read_bytes())


def complete_rotation(session: Session, domain: str) -> str:
    """Switch signing to the staged key. Returns the old key's path (left on disk: the old record
    may be removed from DNS, and the file by the caller, once nothing in flight uses it)."""
    row = _row(session, domain)
    if not (row.next_selector and row.next_key_path):
        raise DkimError(f"{row.name} has no rotation staged")
    old = row.key_path
    row.selector, row.key_path = row.next_selector, row.next_key_path
    row.next_selector, row.next_key_path = "", ""
    session.flush()
    return old


def drop_domain_key(session: Session, domain: str, directory: Path | None = None) -> list[str]:
    """Remove a domain's key (and any staged one) from its row. The files go too when they are
    under ``directory``; any other path (an env-seeded key elsewhere) is left alone. Returns the
    paths removed from the row."""
    row = _row(session, domain)
    paths = [p for p in (row.key_path, row.next_key_path) if p]
    row.selector = row.key_path = row.next_selector = row.next_key_path = ""
    session.flush()
    if directory is not None:
        root = directory.resolve()
        for p in paths:
            path = Path(p)
            if path.parent.resolve() == root:
                path.unlink(missing_ok=True)
    return paths


def rows_as_mapping(session: Session) -> Mapping[str, tuple[str, str]]:
    """``domain -> (selector, next_selector)``, for a page."""
    return {r.name: (r.selector, r.next_selector) for r in session.scalars(select(MailDomain))}
