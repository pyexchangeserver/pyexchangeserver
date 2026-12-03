"""The Domains panel's store functions (each runs inside ONE ``DbWork`` call). They take ids and
plain values and answer plain values: a refusal is an :class:`Outcome`, never an exception, and
the transaction it ran in has changed nothing.

WRITE TABLE (README, "What each app package has"). Domains are server administration, not mailbox
data: EWS and EAS have no counterpart, so there is no parity test; each write below is audited in
its own transaction, and ``tests/web/admin`` pins them.

=============== ============================================ ===============================
function        stored                                       written by
=============== ============================================ ===============================
add_domain      a ``MailDomain`` row and its first DKIM key  ``dkim.make_domain_key``
remove_domain   the row, its probes and its DKIM key         ``dkim.drop_domain_key``
make_key        the first DKIM key of a domain               ``dkim.make_domain_key``
stage_rotation  a staged next selector and key               ``dkim.stage_rotation``
cancel_rotation the staged key dropped                       ``dkim.cancel_rotation``
switch_rotation the staged selector becomes the signer       ``dkim.complete_rotation``
save_checks     the last DNS check's counts on the row       (this module)
=============== ============================================ ===============================

The other functions (``list_domains``, ``load_inputs``, ``address_count``) only read.

The DNS checker is given a :class:`~pyexchangeserver.adminops.dnscheck.DomainSpec` built here from
the stored row, the wizard's answers (``setup_domain`` in the settings table) and the config: a
name or a resolver the request typed never reaches it, only the id of a stored domain.
"""

from __future__ import annotations

import json
import re
import socket
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ....adminops import audit, dkim, notices
from ....adminops.audit import Actor
from ....adminops.dnscheck import DomainSpec
from ....config import Config
from ....store.models import MailDomain, MailProbe, ServerSetting, User, UserAddress

#: The selector a new domain's first key is made under.
FIRST_SELECTOR = "mail"
MAX_DOMAIN = 253
WIZARD_KEY = "setup_domain"

#: ``(ipv4, ipv6)`` of a host name, either may be ``None``.
HostResolver = Callable[[str], tuple[str | None, str | None]]


def resolve_host(host: str) -> tuple[str | None, str | None]:
    """The addresses of ``host`` as this machine's resolver sees them (a blocking call)."""
    v4: str | None = None
    v6: str | None = None
    try:
        for family, _t, _p, _c, sockaddr in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM):
            if family == socket.AF_INET and v4 is None:
                v4 = str(sockaddr[0])
            elif family == socket.AF_INET6 and v6 is None:
                v6 = str(sockaddr[0])
    except OSError:
        pass
    return v4, v6


@dataclass(frozen=True)
class Outcome:
    ok: bool
    message: str = ""
    domain_id: int = 0
    name: str = ""


@dataclass(frozen=True)
class DomainRow:
    id: int
    name: str
    is_primary: bool
    has_key: bool
    rotating: bool
    addresses: int
    #: ``(records correct, records needed)`` from the last time the page checked, if it did.
    checks: tuple[int, int] | None
    checked_at: datetime | None


@dataclass(frozen=True)
class Inputs:
    """Everything a check of one domain needs that is stored (no key bytes, no network)."""

    id: int
    name: str
    is_primary: bool
    selector: str
    key_path: str
    next_selector: str
    next_key_path: str
    mail_host: str
    webmail_host: str
    helo_name: str
    ipv4: str | None
    ipv6: str | None
    inbound_ready: bool
    addresses: int
    stored_checks: tuple[int, int] | None
    stored_mx: bool


def _mx_of(raw: str) -> bool:
    """Whether the last stored check found the MX record right."""
    try:
        data = json.loads(raw) if raw else None
    except ValueError:
        return False
    return isinstance(data, dict) and data.get("mx") is True


def _checks_of(raw: str) -> tuple[int, int] | None:
    try:
        data = json.loads(raw) if raw else None
    except ValueError:
        return None
    if (
        isinstance(data, dict)
        and isinstance(data.get("ok"), int)
        and isinstance(data.get("of"), int)
    ):
        return data["ok"], data["of"]
    return None


def _like_domain(column: Any, name: str) -> Any:  # noqa: ANN401 - a SQL expression
    return func.lower(column).endswith("@" + name, autoescape=True)


def address_count(session: Session, name: str) -> int:
    """How many addresses (primary or alias) end in ``@name``."""
    users = session.scalar(
        select(func.count()).select_from(User).where(_like_domain(User.primary_address, name))
    )
    aliases = session.scalar(
        select(func.count()).select_from(UserAddress).where(_like_domain(UserAddress.address, name))
    )
    return int(users or 0) + int(aliases or 0)


def list_domains(session: Session) -> list[DomainRow]:
    rows = session.scalars(
        select(MailDomain).order_by(MailDomain.is_primary.desc(), MailDomain.name)
    ).all()
    return [
        DomainRow(
            id=r.id,
            name=r.name,
            is_primary=r.is_primary,
            has_key=bool(r.selector and r.key_path),
            rotating=bool(r.next_selector),
            addresses=address_count(session, r.name),
            checks=_checks_of(r.checks_json),
            checked_at=r.checks_at,
        )
        for r in rows
    ]


def _wizard(session: Session) -> dict[str, Any]:
    row = session.get(ServerSetting, WIZARD_KEY)
    if row is None or not row.value:
        return {}
    try:
        data = json.loads(row.value)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _text(value: object) -> str:
    return value.strip().lower().rstrip(".") if isinstance(value, str) else ""


def load_inputs(session: Session, domain_id: int, config: Config) -> Inputs | None:
    """The stored facts for checking ``domain_id``.

    The server's own mail host and addresses are one thing for every domain on it: the wizard's
    answers when it ran, else ``HELO_NAME`` and the primary row (an env-only box). A domain row's
    own ``mail_host`` wins when it has one.
    """
    row = session.get(MailDomain, domain_id)
    if row is None:
        return None
    info = _wizard(session)
    primary = session.scalar(select(MailDomain).where(MailDomain.is_primary.is_(True)))
    server_host = (
        _text(info.get("mail_host"))
        or _text(config.helo_name)
        or (primary.mail_host if primary is not None else "")
        or f"mail.{row.name}"
    )
    mail_host = _text(row.mail_host) or server_host
    webmail = _text(info.get("webmail_host")) if info else ""
    if not webmail and config.web_origin:
        webmail = _text(
            re.sub(r"^[a-z]+://", "", config.web_origin.lower()).split("/")[0].split(":")[0]
        )
    webmail = webmail or f"webmail.{row.name}"
    ipv4 = str(info.get("ipv4") or "") or None
    ipv6 = str(info.get("ipv6") or "") or None
    return Inputs(
        id=row.id,
        name=row.name,
        is_primary=row.is_primary,
        selector=row.selector,
        key_path=row.key_path,
        next_selector=row.next_selector,
        next_key_path=row.next_key_path,
        mail_host=mail_host,
        webmail_host=webmail,
        helo_name=_text(config.helo_name) or mail_host,
        ipv4=ipv4,
        ipv6=ipv6,
        inbound_ready=config.inbound_auth_enabled,
        addresses=address_count(session, row.name),
        stored_checks=_checks_of(row.checks_json),
        stored_mx=_mx_of(row.checks_json),
    )


def build_spec(
    inputs: Inputs, *, staged: bool = False, resolver: HostResolver = resolve_host
) -> DomainSpec | None:
    """The :class:`DomainSpec` for the domain's current key (or the staged one), or ``None`` when
    that key is missing or unreadable. Reads a key file and may resolve the mail host: call it off
    the event loop."""
    selector = inputs.next_selector if staged else inputs.selector
    key_path = inputs.next_key_path if staged else inputs.key_path
    if not (selector and key_path):
        return None
    try:
        pem = Path(key_path).read_bytes()
        public = dkim.public_txt_value(pem).split("p=", 1)[1]
    except (OSError, ValueError, IndexError):
        return None
    ipv4, ipv6 = inputs.ipv4, inputs.ipv6
    if not (ipv4 or ipv6):
        ipv4, ipv6 = resolver(inputs.mail_host)
    return DomainSpec(
        name=inputs.name,
        mail_host=inputs.mail_host,
        webmail_host=inputs.webmail_host,
        selector=selector,
        dkim_public_key=public,
        ipv4=ipv4,
        ipv6=ipv6,
        helo_name=inputs.helo_name,
        is_primary=inputs.is_primary,
        dkim_private_key_pem=pem,
        inbound_ready=inputs.inbound_ready,
    )


def save_checks(session: Session, domain_id: int, right: int, needed: int, *, mx_ok: bool) -> None:
    """Remember how the last check came out (the list shows the counts, the dashboard's launch
    checklist reads ``mx``). No row, no change."""
    row = session.get(MailDomain, domain_id)
    if row is None:
        return
    row.checks_json = json.dumps({"ok": right, "of": needed, "mx": mx_ok})
    row.checks_at = datetime.now(UTC)


# -- add and remove ---------------------------------------------------------------------------


def add_domain(session: Session, raw: str, *, actor: Actor, config: Config) -> Outcome:
    """Make the row and its DKIM key. Hot: the caller reloads the signers after the commit."""
    typed = raw.strip()
    if not typed or len(typed) > MAX_DOMAIN:
        return Outcome(False, "Type the domain name, like example.com.")
    try:
        name = dkim.validate_domain_name(typed)
    except dkim.KeygenError:
        return Outcome(
            False, "That does not look like a domain name. Use something like example.com."
        )
    if session.scalar(select(MailDomain.id).where(MailDomain.name == name)) is not None:
        return Outcome(False, f"{name} is already one of this server's domains.")
    row = MailDomain(name=name)
    session.add(row)
    session.flush()
    try:
        dkim.make_domain_key(session, name, FIRST_SELECTOR, config.dkim_dir)
    except dkim.DkimError as error:
        session.rollback()
        return Outcome(False, f"The signing key could not be made: {error}")
    audit.record(
        session,
        action="domain-add",
        actor=actor.address,
        actor_id=actor.id,
        ip=actor.ip,
        target=name,
        detail={"selector": FIRST_SELECTOR},
    )
    notices.notify_admins(
        session,
        notices.Notice(
            kind="domain-added",
            subject=f"Domain added: {notices.clean(name, 80)}",
            body=(
                f"The domain {notices.clean(name)} was added to this server by "
                f"{notices.clean(actor.address)}, with a signing key.\n\n"
                "If you did not expect this, check the audit log.\n"
            ),
        ),
    )
    return Outcome(True, domain_id=row.id, name=name)


def remove_domain(
    session: Session, domain_id: int, typed: str, *, actor: Actor, config: Config
) -> Outcome:
    row = session.get(MailDomain, domain_id)
    if row is None:
        return Outcome(False, "That domain does not exist.")
    if typed.strip().lower().rstrip(".") != row.name:
        return Outcome(False, f"Type the domain's name, {row.name}, to confirm.")
    if row.is_primary:
        return Outcome(
            False,
            f"{row.name} is this server's main domain, and it cannot be removed here.",
        )
    used = address_count(session, row.name)
    if used:
        return Outcome(
            False,
            f"{used} address(es) still use {row.name}. Remove or move them first (Users), "
            "then remove the domain.",
        )
    name = row.name
    for probe in session.scalars(select(MailProbe).where(MailProbe.domain_id == row.id)):
        session.delete(probe)
    dkim.drop_domain_key(session, name, config.dkim_dir)
    session.delete(row)
    session.flush()
    audit.record(
        session,
        action="domain-remove",
        actor=actor.address,
        actor_id=actor.id,
        ip=actor.ip,
        target=name,
    )
    notices.notify_admins(
        session,
        notices.Notice(
            kind="domain-removed",
            subject=f"Domain removed: {notices.clean(name, 80)}",
            body=(
                f"The domain {notices.clean(name)} was removed from this server by "
                f"{notices.clean(actor.address)}.\n\nIts DKIM key was removed too. "
                "If you did not expect this, check the audit log.\n"
            ),
        ),
    )
    return Outcome(True, name=name)


# -- DKIM -------------------------------------------------------------------------------------


def make_key(session: Session, domain_id: int, *, actor: Actor, config: Config) -> Outcome:
    row = session.get(MailDomain, domain_id)
    if row is None:
        return Outcome(False, "That domain does not exist.")
    try:
        dkim.make_domain_key(session, row.name, FIRST_SELECTOR, config.dkim_dir)
    except dkim.DkimError as error:
        session.rollback()
        return Outcome(False, str(error))
    audit.record(
        session,
        action="dkim-key-made",
        actor=actor.address,
        actor_id=actor.id,
        ip=actor.ip,
        target=row.name,
        detail={"selector": FIRST_SELECTOR},
    )
    return Outcome(True, domain_id=row.id, name=row.name)


def stage_rotation(
    session: Session, domain_id: int, selector: str, *, actor: Actor, config: Config
) -> Outcome:
    row = session.get(MailDomain, domain_id)
    if row is None:
        return Outcome(False, "That domain does not exist.")
    try:
        chosen = dkim.normalize_selector(selector)
    except dkim.KeygenError:
        return Outcome(False, "The key name may only use letters, digits and dashes.")
    try:
        dkim.stage_rotation(session, row.name, chosen, config.dkim_dir)
    except dkim.DkimError as error:
        session.rollback()
        return Outcome(False, str(error))
    audit.record(
        session,
        action="dkim-rotation-staged",
        actor=actor.address,
        actor_id=actor.id,
        ip=actor.ip,
        target=row.name,
        detail={"next_selector": chosen, "selector": row.selector},
    )
    return Outcome(True, domain_id=row.id, name=row.name)


def cancel_rotation(session: Session, domain_id: int, *, actor: Actor, config: Config) -> Outcome:
    row = session.get(MailDomain, domain_id)
    if row is None:
        return Outcome(False, "That domain does not exist.")
    try:
        dropped = dkim.cancel_rotation(session, row.name, config.dkim_dir)
    except dkim.DkimError as error:
        session.rollback()
        return Outcome(False, str(error))
    audit.record(
        session,
        action="dkim-rotation-cancelled",
        actor=actor.address,
        actor_id=actor.id,
        ip=actor.ip,
        target=row.name,
        detail={"next_selector": dropped},
    )
    return Outcome(True, domain_id=row.id, name=row.name)


def switch_rotation(session: Session, domain_id: int, *, actor: Actor) -> Outcome:
    """Sign with the staged key from now on. The caller has already seen the checks pass."""
    row = session.get(MailDomain, domain_id)
    if row is None:
        return Outcome(False, "That domain does not exist.")
    old_selector, new_selector = row.selector, row.next_selector
    try:
        dkim.complete_rotation(session, row.name)
    except dkim.DkimError as error:
        session.rollback()
        return Outcome(False, str(error))
    audit.record(
        session,
        action="dkim-rotation-switched",
        actor=actor.address,
        actor_id=actor.id,
        ip=actor.ip,
        target=row.name,
        detail={"from": old_selector, "to": new_selector},
    )
    notices.notify_admins(
        session,
        notices.Notice(
            kind="dkim-switched",
            subject=f"Signing key changed: {notices.clean(row.name, 80)}",
            body=(
                f"Mail from {notices.clean(row.name)} is now signed with the key "
                f"{notices.clean(new_selector)} (it was {notices.clean(old_selector)}); the change "
                f"was made by {notices.clean(actor.address)}.\n\n"
                "If you did not expect this, check the audit log.\n"
            ),
        ),
    )
    return Outcome(True, domain_id=row.id, name=row.name)
