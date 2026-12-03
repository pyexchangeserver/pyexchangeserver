"""The mail domains this server handles, as rows of ``mail_domain``.

:func:`sync_from_config` runs at start-up and makes a row for every domain it finds in the users'
addresses, the aliases and the env DKIM settings. The env settings only **seed** a row's key
paths: once a row exists it is the truth, and a later run neither changes nor removes it.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import Config
from ..mailaddr import domain_a_label
from ..store.models import MailDomain, User, UserAddress
from . import audit
from .audit import CLI, Actor

log = logging.getLogger(__name__)


def normalize_domain(name: str) -> str:
    """The stored spelling of a mail domain: lower case, no trailing dot, and an
    internationalised name as its A-label (``xn--...``), so a name typed in either form is one row.
    A name no label conversion accepts is returned lower-cased as typed (the caller's own
    validation refuses it)."""
    cleaned = name.strip().rstrip(".").lower()
    if cleaned.isascii():
        return cleaned
    try:
        return domain_a_label(cleaned)
    except ValueError:
        return cleaned


def address_domain(address: str) -> str:
    """The domain of ``local@domain`` (lower case), or ``""`` when there is no ``@``."""
    _, at, domain = address.rpartition("@")
    return normalize_domain(domain) if at else ""


def has_domain(session: Session, name: str) -> bool:
    return (
        session.scalar(select(MailDomain.id).where(MailDomain.name == normalize_domain(name)))
        is not None
    )


def mail_domain_names(session: Session) -> tuple[str, ...]:
    """The server's mail domains, the primary first and then by name: the choices of the admin
    panel's address fields (an account or an alias can only be in one of them)."""
    rows = session.execute(select(MailDomain.name, MailDomain.is_primary)).all()
    return tuple(name for name, _primary in sorted(rows, key=lambda r: (not r[1], r[0])))


def ensure_domain(session: Session, name: str, *, actor: Actor = CLI) -> bool:
    """Make the ``mail_domain`` row (no key, nothing else) when the domain has none; ``True`` when
    it was made, and then one audit row says so. The command line calls this when it makes an
    account or an alias, so that every address the server holds is in a domain it knows."""
    name = normalize_domain(name)
    if not name or has_domain(session, name):
        return False
    session.add(MailDomain(name=name))
    session.flush()
    audit.record(
        session,
        action="domain-add",
        actor=actor.address,
        actor_id=actor.id,
        ip=actor.ip,
        target=name,
        detail={"how": "with an account or alias, no key"},
    )
    return True


@dataclass
class SyncResult:
    """What a sync did: the names of the rows it created."""

    created: list[str] = field(default_factory=list)


def sync_from_config(session: Session, config: Config) -> SyncResult:
    """Make a ``mail_domain`` row for every domain in use that has none. Idempotent."""
    existing = {name for (name,) in session.execute(select(MailDomain.name))}
    result = SyncResult()

    def make(name: str, *, selector: str = "", key_path: str = "", primary: bool = False) -> None:
        name = normalize_domain(name)
        if not name or name in existing:
            return
        session.add(MailDomain(name=name, selector=selector, key_path=key_path, is_primary=primary))
        existing.add(name)
        result.created.append(name)

    # The env DKIM settings first, so a row they seed carries the key paths.
    if config.dkim_domain and config.dkim_selector and config.dkim_key_path:
        make(
            config.dkim_domain,
            selector=config.dkim_selector,
            key_path=str(config.dkim_key_path),
            primary=True,
        )
    elif config.dkim_domain:
        make(config.dkim_domain, primary=True)
    for domain, selector, key_path in config.dkim_keys:
        make(domain, selector=selector, key_path=str(key_path))

    for (address,) in session.execute(select(User.primary_address).order_by(User.id)):
        make(address_domain(address))
    for (address,) in session.execute(select(UserAddress.address).order_by(UserAddress.id)):
        make(address_domain(address))

    session.flush()
    if result.created:
        log.info("mail domains added from the configuration: %s", ", ".join(result.created))
    return result
