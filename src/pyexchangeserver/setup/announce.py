"""The line the operator reads in the journal and in the terminal: URL, token, fingerprint."""

from __future__ import annotations

import logging
import socket

from ..config import Config
from .preflight import _is_public, _local_address

#: The one logger that may carry the token. A test pins that nothing else does.
announce_log = logging.getLogger("pyexchangeserver.setup.announce")


def setup_host() -> str:
    for family in ("4", "6"):
        address = _local_address(family)
        if address and _is_public(address):
            return f"[{address}]" if ":" in address else address
    address = _local_address("4")
    return address or socket.gethostname()


def setup_url(config: Config, host: str | None = None) -> str:
    port = config.setup_port or 8445
    return f"https://{host or setup_host()}:{port}/"


def announcement(config: Config, token: str, fingerprint: str, host: str | None = None) -> str:
    return (
        "FIRST-RUN SETUP\n"
        f"  Open:        {setup_url(config, host)}\n"
        f"  Token:       {token}   (one hour; `pyexchange-admin setup-url` makes a new one)\n"
        f"  Certificate: SHA-256 {fingerprint}   (the browser will warn: compare it)"
    )


def announce(config: Config, token: str, fingerprint: str) -> None:
    announce_log.warning("%s", announcement(config, token, fingerprint))
