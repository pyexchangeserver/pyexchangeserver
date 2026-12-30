"""The daily certificate renewal of direct mode.

In direct mode the wizard orders a Let's Encrypt certificate once; nothing used to renew it, so
about 90 days later HTTPS, EAS, EWS and SMTP TLS failed. :class:`CertRenewal` is the daily task: it
runs beside the listeners (``serve_direct`` starts it), uses the **same**
:class:`ChallengeResponder` the port-80 listener answers from, renews the names the certificate
already has when 30 days are left (:func:`~pyexchangeserver.adminops.acme.renew_if_due`), and the
:class:`CertWatcher` picks the new files up (it is also asked at once, so no restart is needed).

The certificate also follows the mail domains (``domains``): every domain the server handles has
its ``autodiscover.<domain>`` name on it, so a device that sets up an address of an added domain
gets a certificate for the name it asked for. A new name is added once its DNS leads to this server
(the addresses of the certificate's other names), so a domain whose records are not published yet
cannot make an order fail; a name of a removed domain is dropped. A name already on the certificate
stays while its domain does, whatever one DNS lookup says. The names are compared every
``names_interval`` (15 minutes); a different set orders a new certificate at once.

A stored pair that no server could start with (a chain cut off in its second certificate, a key of
another certificate) is renewed like one that expires, however much time its first certificate has.
A chain file that is empty, gone or damaged from its beginning names no host any more; the names are
then those it had at the last look, and the first look is at the start, when the server has just
loaded the pair.

A failure is logged at ERROR, retried after ``retry`` seconds (not daily: a day is a long time to
wait with 30 days left, and Let's Encrypt allows five failures an hour), and written to
``renewal.json`` beside the certificate. The monitor reads that file in its certificate check
(``pyxops/checks.py``), so a renewal that keeps failing is an alert while there are still weeks of
validity left, and at once when no server could start with the stored pair (``damaged``).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import aiohttp
import dns.asyncresolver
import dns.exception

from .adminops.acme import (
    LETSENCRYPT_PRODUCTION,
    CertStore,
    ChallengeResponder,
    leaf_info,
    renew_if_due,
    write_atomic,
)
from .config import Config
from .tlsreload import CertWatcher

log = logging.getLogger(__name__)

STATUS_FILE = "renewal.json"
DAY = 86400.0
#: Let's Encrypt asks for no more than five failed orders an hour per name; six hours is gentle.
RETRY_AFTER_FAILURE = 6 * 3600.0
#: The server has just started: let the listeners come up before the first check.
FIRST_CHECK_DELAY = 300.0
#: How often the names are compared with the mail domains (a domain added in the admin panel).
NAMES_INTERVAL = 900.0
AUTODISCOVER = "autodiscover."
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
MAX_ERROR_CHARS = 300


def status_path(directory: Path) -> Path:
    return directory / STATUS_FILE


def read_status(directory: Path) -> dict[str, Any] | None:
    """The last renewal record (``None`` when there is none or it cannot be read)."""
    try:
        data = json.loads(status_path(directory).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


async def resolve_addresses(host: str) -> set[str]:
    """The A and AAAA addresses ``host`` leads to (CNAMEs followed); empty when it has none."""
    found: set[str] = set()
    resolver = dns.asyncresolver.Resolver()
    for rdtype in ("A", "AAAA"):
        try:
            answer = await resolver.resolve(host, rdtype, lifetime=6.0)
        except (dns.exception.DNSException, OSError):
            continue
        found.update(r.to_text() for r in answer)
    return found


async def wanted_names(
    current: frozenset[str],
    domains: list[str],
    resolve: Callable[[str], Awaitable[set[str]]] = resolve_addresses,
) -> set[str]:
    """The names the certificate should cover: its own names that are not autodiscover names, the
    autodiscover name of every mail domain it already has, and the autodiscover name of each other
    mail domain whose DNS leads where those own names lead."""
    hosts = {n for n in current if not n.startswith(AUTODISCOVER)}
    wanted_domains = {d.lower().rstrip(".") for d in domains if d}
    kept = {
        n
        for n in current
        if n.startswith(AUTODISCOVER) and n[len(AUTODISCOVER) :] in wanted_domains
    }
    new = sorted(
        f"{AUTODISCOVER}{d}" for d in wanted_domains if f"{AUTODISCOVER}{d}" not in current
    )
    added: set[str] = set()
    if new:
        ours: set[str] = set()
        for host in sorted(hosts):
            ours |= await resolve(host)
        if ours:
            for name in new:
                if await resolve(name) & ours:
                    added.add(name)
                else:
                    log.info("%s is not on the certificate yet: its DNS does not lead here", name)
    return hosts | kept | added


def renewal_for(
    config: Config,
    responder: ChallengeResponder,
    watcher: CertWatcher | None,
    **kwargs: Any,
) -> CertRenewal | None:
    """The task for this configuration, or ``None``. Only a certificate the wizard made (a
    ``fullchain.pem`` and a ``privkey.pem`` side by side, in direct mode) is renewed here; a
    certificate somebody else manages stays theirs."""
    cert, key = config.tls_cert, config.tls_key
    if not config.direct_tls or cert is None or key is None:
        return None
    if cert.name != "fullchain.pem" or key.name != "privkey.pem" or cert.parent != key.parent:
        return None
    return CertRenewal(CertStore(cert.parent), responder, watcher=watcher, **kwargs)


class CertRenewal:
    def __init__(
        self,
        store: CertStore,
        responder: ChallengeResponder,
        *,
        directory_url: str = LETSENCRYPT_PRODUCTION,
        watcher: CertWatcher | None = None,
        interval: float = DAY,
        retry: float = RETRY_AFTER_FAILURE,
        first_delay: float = FIRST_CHECK_DELAY,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        domains: Callable[[], list[str]] | None = None,
        resolve: Callable[[str], Awaitable[set[str]]] = resolve_addresses,
        names_interval: float = NAMES_INTERVAL,
    ) -> None:
        self.store = store
        self.responder = responder
        self.directory_url = directory_url
        self.watcher = watcher
        self.interval, self.retry, self.first_delay = interval, retry, first_delay
        self._sleep = sleep
        self._clock = clock
        #: The mail domains (``None``: the certificate keeps the names it has).
        self._domains = domains
        self._resolve = resolve
        self.names_interval = names_interval
        self.failures = 0
        #: The names the stored certificate had when it could last be read (``None``: never).
        self._names: frozenset[str] | None = None

    def _stored_names(self) -> frozenset[str]:
        """The names of the stored certificate, or those it had at the last look when its file does
        not tell any more. ``ValueError`` when neither is known."""
        chain = self.store.current_chain()
        try:
            self._names = leaf_info(chain or b"")[1]
        except ValueError:
            if self._names is None:
                raise
        return self._names

    async def run_once(self) -> str:
        """One check. ``"renewed"``, ``"not due"`` or ``"failed"``; never raises."""
        try:
            names = self._stored_names()
        except OSError as exc:  # (a wrong owner for a minute, a disk error: the task goes on)
            return self._failed(f"the stored certificate cannot be read: {type(exc).__name__}")
        except ValueError:
            return self._failed("the stored certificate cannot be read")
        if not names:
            return self._failed("the stored certificate names no host")
        try:
            if self._domains is not None:
                names = frozenset(await wanted_names(names, self._domains(), self._resolve))
            async with aiohttp.ClientSession() as http:
                issued = await renew_if_due(
                    self.store,
                    self.responder,
                    sorted(names),
                    directory_url=self.directory_url,
                    now=self._clock(),
                    session=http,
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - the task must outlive any one failure
            return self._failed(f"{type(exc).__name__}: {exc}")
        if issued is None:
            self._record("not due", "")
            return "not due"
        log.info("TLS certificate renewed for %s", ", ".join(sorted(names)))
        self._record("renewed", "")
        if self.watcher is not None:
            try:
                await self.watcher.check_once()
            except Exception:  # noqa: BLE001 - the watcher's own interval picks it up anyway
                log.warning("the renewed certificate could not be loaded at once", exc_info=True)
        return "renewed"

    def _failed(self, why: str) -> str:
        log.error("TLS certificate renewal failed: %s", _CONTROL.sub("?", why)[:MAX_ERROR_CHARS])
        self._record("failed", why)
        return "failed"

    def _record(self, outcome: str, error: str) -> None:
        ok = outcome != "failed"
        self.failures = 0 if ok else self.failures + 1
        previous = read_status(self.store.directory) or {}
        now = self._clock()
        record: dict[str, Any] = {
            "checked_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "outcome": outcome,
            "ok": ok,
            "error": _CONTROL.sub("?", error)[:MAX_ERROR_CHARS],
            "failures": self.failures,
            "damaged": not ok and not self._can_start(),
            "last_success_at": (
                now.strftime("%Y-%m-%dT%H:%M:%SZ") if ok else previous.get("last_success_at", "")
            ),
        }
        try:
            write_atomic(
                status_path(self.store.directory),
                (json.dumps(record, sort_keys=True) + "\n").encode(),
                0o644,
            )
        except OSError:
            log.warning("the renewal record could not be written", exc_info=True)

    def _can_start(self) -> bool:
        """Whether a server started now would come up with the stored pair."""
        try:
            return self.store.usable()
        except OSError:  # (it cannot read the pair, and neither could the other)
            return False

    async def run(self) -> None:
        """Forever (until cancelled): a first check soon after start, then daily (every
        ``names_interval`` when the names follow the mail domains)."""
        with contextlib.suppress(OSError, ValueError):
            self._stored_names()
        await self._sleep(self.first_delay)
        steady = self.interval if self._domains is None else min(self.interval, self.names_interval)
        while True:
            outcome = await self.run_once()
            await self._sleep(self.retry if outcome == "failed" else steady)
