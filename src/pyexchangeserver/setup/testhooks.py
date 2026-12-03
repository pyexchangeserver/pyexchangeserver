"""Test-only seams of setup mode (the end-to-end rehearsal, ``tests/rehearsal``).

Off unless ``PYEXCHANGE_SETUP_TEST_HOOKS`` names a JSON file, and then only with
``PYEXCHANGE_WEB_DEV`` on (the development switch of the web UI) and every listen address a
loopback one. Otherwise the variable makes setup mode refuse to start (never a silent fake DNS).

The file may hold:

* ``dns``: ``{"<name>|<TYPE>": ["value", ...]}`` :
  what the DNS checker is told, whatever server it asks. The file is read again for every
  question, so a test can publish records while the wizard runs. A missing key is NODATA.
* ``smtp25``: the host name the "can reach port 25" check reports.
* ``acme_directory``: the ACME directory URL the certificate step uses instead of Let's Encrypt.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import aiohttp

from ..adminops.acme import CertStore, renew_if_due
from ..adminops.dnscheck import Answer, answer_txt, answer_values
from ..config import Config, is_loopback_host
from .app import SetupContext

ENV = "PYEXCHANGE_SETUP_TEST_HOOKS"


class HooksRefusedError(RuntimeError):
    """The hooks were asked for outside development."""


class TableResolver:
    """Answers DNS questions from the hooks file, ignoring which server is asked."""

    def __init__(self, path: Path) -> None:
        self._path = path

    def _table(self) -> dict[str, Any]:
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8")).get("dns", {})
        except (OSError, ValueError):
            return {}
        return raw if isinstance(raw, dict) else {}

    async def query(self, server: str, name: str, rdtype: str, *, recursion: bool) -> Answer:
        found = self._table().get(f"{name.rstrip('.').lower()}|{rdtype.upper()}")
        if not isinstance(found, list) or not found:
            return Answer("nodata")
        values = [str(v) for v in found]
        if rdtype.upper() == "TXT":
            return answer_txt(*values)
        return answer_values(*values)


class Hooks:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
        self.resolver = TableResolver(path)

    def install(self, config: Config, ctx: SetupContext) -> None:
        """Replace the seams of ``ctx`` that would touch the network."""
        host = str(self.data.get("smtp25") or "mx.example.test")

        async def reach() -> tuple[bool, str]:
            return True, host

        async def no_lookup() -> list[str]:
            return []

        ctx.probes.connect_25 = reach
        ctx.probes.dns_lookup_public = no_lookup
        directory = self.data.get("acme_directory")
        if directory:

            async def issue(names: list[str], email: str | None) -> None:
                store = CertStore(Path(config.state_dir or ".") / "tls")
                async with aiohttp.ClientSession() as http:
                    await renew_if_due(
                        store,
                        ctx.responder,
                        names,
                        directory_url=str(directory),
                        contact_email=email,
                        session=http,
                    )

            ctx.issue = issue


def load(config: Config) -> Hooks | None:
    """The hooks, or ``None`` when the variable is not set; refused without WEB_DEV."""
    raw = os.environ.get(ENV, "").strip()
    if not raw:
        return None
    if not config.web_dev:
        raise HooksRefusedError(f"{ENV} is only honoured together with PYEXCHANGE_WEB_DEV")
    # the same rule web_startup_errors applies to WEB_DEV once the web UI is on, applied here to
    # every address setup mode would listen on
    if not all(is_loopback_host(h) for h in (*config.web_host, *config.http_host)):
        raise HooksRefusedError(f"{ENV} is only honoured when every listen address is loopback")
    return Hooks(Path(raw))
