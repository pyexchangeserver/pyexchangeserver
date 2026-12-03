"""The admin IP allow-list: which client addresses may reach ``/admin``.

The setting is ``ADMIN_ALLOW_IPS`` (comma-separated IPs and CIDRs; empty = everyone). It is HOT:
the web gate reads it again from ``server_setting`` (a short cache) and needs no restart, which is
what lets root clear a list that locks the admins out (``pyexchange-admin admin-allow-clear``) and
the panel change it. When the environment sets the key the env file wins as everywhere else and the
list of the running :class:`~pyexchangeserver.config.Config` is the one.

:func:`check_proposal` is what the settings panel calls before it saves: a list that excludes the
address the admin is using is refused.
"""

from __future__ import annotations

import ipaddress

from sqlalchemy.orm import Session

from ..config import Config, _parse_networks
from ..store.models import ServerSetting
from .settings import EDITABLE, SettingsError, env_locked, normalize

KEY = "ADMIN_ALLOW_IPS"


def networks_of(value: str) -> tuple[str, ...]:
    """The canonical networks of a stored value (entries that are not networks are dropped)."""
    return _parse_networks(value)[0]


def effective_networks(session: Session, config: Config) -> tuple[str, ...]:
    """The allow-list in force now: the config's if the environment sets it, else the stored one."""
    if env_locked(KEY):
        return config.admin_allow_ips
    row = session.get(ServerSetting, KEY)
    return networks_of(row.value) if row is not None else ()


def contains(networks: tuple[str, ...], client_ip: str) -> bool:
    """Whether ``client_ip`` is allowed by ``networks`` (empty = everyone). An address that is
    missing or unreadable matches no network: with a list, the unknown are refused."""
    if not networks:
        return True
    try:
        address = ipaddress.ip_address(client_ip)
    except ValueError:
        return False
    # An IPv4-mapped IPv6 address is judged as the IPv4 address it stands for.
    mapped = getattr(address, "ipv4_mapped", None)
    if mapped is not None:
        address = mapped
    return any(address in ipaddress.ip_network(net) for net in networks)


def check_proposal(raw: str, client_ip: str) -> str:
    """The stored form of a proposed list, or :class:`SettingsError`.

    Refused: a value that is not a list of IPs and CIDRs, and a list that excludes ``client_ip``,
    the address the admin saving it is coming from (it would lock them out at once).
    """
    value = normalize(EDITABLE[KEY], raw)
    nets = networks_of(value)
    if nets and not contains(nets, client_ip):
        shown = client_ip or "unknown"
        raise SettingsError(
            f"Not saved: your address ({shown}) is not in this list, so it would lock you out. "
            "Add it, or leave the list empty to allow everyone."
        )
    return value
