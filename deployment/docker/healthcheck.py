"""The image's HEALTHCHECK: exit 0 while the server answers, 1 otherwise.

Normal mode: the SMTP port (PYEXCHANGE_SMTP_PORT) gives a 220 greeting. Setup mode (the first run,
before the wizard has finished): that port is closed and the setup port (PYEXCHANGE_SETUP_PORT)
accepts a connection. Run with ``python -I``; it reads only those two names and talks to the
loopback address of its own container.
"""

from __future__ import annotations

import os
import socket
import sys


def _port(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


def smtp_answers(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
            sock.settimeout(5)
            greeting = sock.recv(256)
            sock.sendall(b"QUIT\r\n")
            return greeting.startswith(b"220")
    except OSError:
        return False


def port_accepts(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=5):
            return True
    except OSError:
        return False


def main() -> int:
    if smtp_answers(_port("PYEXCHANGE_SMTP_PORT", 8025)):
        return 0
    if port_accepts(_port("PYEXCHANGE_SETUP_PORT", 0)):
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
