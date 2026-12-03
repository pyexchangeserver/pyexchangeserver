"""Alias addresses of an account, and the MX warning that goes with adding one.

Shared by the CLI (``add-alias`` / ``remove-alias``) and the Users panel. Adding or removing writes
one audit row in the caller's transaction. The MX check is a warning only (the alias is stored
either way: DNS is often changed after) and does network I/O, so a caller runs it OUTSIDE its
transaction: :func:`mx_warning`.
"""

from __future__ import annotations

from collections.abc import Callable, Collection

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..config import Config
from ..store import User, UserAddress, add_alias, remove_alias
from ..store.provisioning import normalize_alias_address
from . import audit
from .accounts import AccountError
from .audit import CLI, Actor
from .domains import address_domain, ensure_domain, has_domain

Lookup = Callable[[str, str], list[str]]


def dns_lookup(name: str, rdtype: str) -> list[str]:
    """The answers (text form) of a DNS query; ``[]`` when there are none or DNS fails."""
    import dns.exception
    import dns.resolver

    try:
        resolver = dns.resolver.Resolver()
        resolver.lifetime = 4.0
        return [rdata.to_text() for rdata in resolver.resolve(name, rdtype)]
    except dns.exception.DNSException:
        return []


def mx_hosts(domain: str, lookup: Lookup) -> list[str]:
    return sorted(
        {
            answer.split()[-1].rstrip(".").lower()
            for answer in lookup(domain, "MX")
            if answer.split()
        }
    )


def alias_mx_warning(
    domain: str, server_names: Collection[str], lookup: Lookup | None = None
) -> str | None:
    """A warning when mail for ``domain`` would not reach this server, else ``None``.

    The domain's MX must name this server (one of ``server_names``: the HELO name and the MX hosts
    of the user's own domain) or a host with one of the same addresses. Only a warning: the alias
    is stored either way (the DNS is often changed after).
    """
    lookup = lookup or dns_lookup
    hosts = mx_hosts(domain, lookup)
    if not hosts:
        return f"{domain} has no MX record (mail for it will not arrive until one is published)"
    names = {n.lower().rstrip(".") for n in server_names if n}
    if any(host in names for host in hosts):
        return None
    ours = {a for name in names for rdtype in ("A", "AAAA") for a in lookup(name, rdtype)}
    theirs = {a for host in hosts for rdtype in ("A", "AAAA") for a in lookup(host, rdtype)}
    if ours & theirs:
        return None
    return (
        f"MX of {domain} is {', '.join(hosts)}, which does not point at this server "
        f"({', '.join(sorted(names)) or 'no server name known'}); mail for the alias will not "
        "arrive here until it does"
    )


def mx_warning(
    config: Config, owner_address: str, alias_address: str, lookup: Lookup | None = None
) -> str | None:
    """The warning for a new alias of ``owner_address`` (``None``: mail for it will arrive).
    Does DNS lookups: call it with no database transaction open."""
    lookup = lookup or dns_lookup
    names = [config.helo_name or ""]
    names += mx_hosts(address_domain(owner_address), lookup)
    return alias_mx_warning(address_domain(alias_address), names, lookup)


class MissingDomainError(AccountError):
    """The alias is in a domain this server has no ``mail_domain`` row for (``domain``)."""

    def __init__(self, domain: str) -> None:
        super().__init__(
            f"{domain} is not one of this server's mail domains. Add the domain first, then "
            "add the alias."
        )
        self.domain = domain


def add(
    session: Session,
    user: User,
    address: str,
    *,
    actor: Actor = CLI,
    create_domain: bool = True,
) -> str:
    """Give ``user`` the alias ``address``; returns the stored (lower-case) form.
    :class:`AccountError` for an address that is malformed or already in use.

    A domain with no ``mail_domain`` row gets one (no key) when ``create_domain`` is on, which is
    what the command line does; the panel passes ``False`` and is refused with
    :class:`MissingDomainError`, so that a domain is added on purpose, in the Domains panel.
    """
    if not create_domain:
        try:
            cleaned = normalize_alias_address(address)
        except ValueError as error:
            raise AccountError(str(error)) from None
        if not has_domain(session, address_domain(cleaned)):
            raise MissingDomainError(address_domain(cleaned))
    try:
        alias = add_alias(session, user, address)
    except ValueError as error:
        raise AccountError(str(error)) from None
    ensure_domain(session, address_domain(alias.address), actor=actor)
    audit.record(
        session,
        action="alias-add",
        actor=actor.address,
        actor_id=actor.id,
        ip=actor.ip,
        target=alias.address,
        detail={"account": user.primary_address},
    )
    return alias.address


def remove(session: Session, address: str, *, owner: User | None = None, actor: Actor = CLI) -> str:
    """Remove the alias ``address`` (of ``owner``, when given: another account's alias is not
    touched). Returns the alias removed; :class:`AccountError` when there is none."""
    found = session.scalar(
        select(UserAddress).where(func.lower(UserAddress.address) == address.strip().lower())
    )
    if found is None or (owner is not None and found.user_id != owner.id):
        raise AccountError(f"No such alias: {address} (a primary address is not removed here)")
    account = found.user.primary_address
    removed = remove_alias(session, found.address)
    assert removed is not None
    audit.record(
        session,
        action="alias-remove",
        actor=actor.address,
        actor_id=actor.id,
        ip=actor.ip,
        target=removed.address,
        detail={"account": account},
    )
    return removed.address
