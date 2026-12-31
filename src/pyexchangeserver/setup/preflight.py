"""What the first-run wizard looks at before it asks for anything.

Every probe is a small function over an injected seam, so tests never touch the network, the disk
or the box. Nothing here asks an outside web service: the public address is read from the local
interfaces and, only when this box sits behind NAT, looked up through DNS.
"""

from __future__ import annotations

import asyncio
import ipaddress
import shutil
import socket
import subprocess
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

import dns.asyncresolver
import dns.exception
import dns.resolver

from ..adminops import deployment

OK, WARN, FAIL = "ok", "warn", "fail"

#: Domains whose mail servers are asked for a port-25 connection (any large public provider).
MX_PROBE_DOMAINS = ("gmail.com", "outlook.com")
MIN_DISK_FAIL = 1 << 30
MIN_DISK_WARN = 5 << 30
MIN_RAM_FAIL = 512 << 20
MIN_RAM_WARN = 1 << 30
#: A clock before this is wrong (the code does not exist earlier).
EARLIEST_PLAUSIBLE = 1_735_689_600  # 2025-01-01


@dataclass(frozen=True)
class Check:
    key: str
    title: str
    status: str  # ok | warn | fail
    text: str  # what was found, plain words
    fix: str = ""  # what to do when it is not ok


@dataclass(frozen=True)
class PublicAddresses:
    ipv4: str | None
    ipv6: str | None
    found_by: str  # "interface" | "dns" | ""


@dataclass
class Probes:
    """The seams. The defaults are the real ones."""

    now: Callable[[], float] = time.time
    disk_free: Callable[[Path], int] = lambda p: shutil.disk_usage(p).free
    ram_total: Callable[[], int] = lambda: _read_ram()
    which: Callable[[str], str | None] = shutil.which
    ntp_synchronized: Callable[[], bool | None] = lambda: _ntp()
    connect_25: Callable[[], Awaitable[tuple[bool, str]]] = field(default=lambda: _connect_25())
    local_address: Callable[[str], str | None] = lambda fam: _local_address(fam)
    dns_lookup_public: Callable[[], Awaitable[list[str]]] = field(default=lambda: _opendns_lookup())


def _read_ram() -> int:
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("MemTotal:"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return 0


def _ntp() -> bool | None:
    exe = shutil.which("timedatectl")
    if exe is None:
        return None
    try:
        out = subprocess.run(  # noqa: S603 - fixed argument list, no shell
            [exe, "show", "-p", "NTPSynchronized", "--value"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return {"yes": True, "no": False}.get(out)


def _local_address(family: str) -> str | None:
    """The address this box would use to reach the internet (no packet is sent)."""
    fam, target = (
        (socket.AF_INET, "192.0.2.1") if family == "4" else (socket.AF_INET6, "2001:db8::1")
    )
    try:
        with socket.socket(fam, socket.SOCK_DGRAM) as sock:
            sock.connect((target, 9))
            return str(sock.getsockname()[0])
    except OSError:
        return None


async def _connect_25() -> tuple[bool, str]:
    """Open port 25 on a public MX with a short timeout. ``(reached, host or reason)``."""
    resolver = dns.asyncresolver.Resolver(configure=False)
    resolver.nameservers = ["1.1.1.1", "8.8.8.8"]
    resolver.lifetime = 4
    last = "no mail server could be looked up"
    for domain in MX_PROBE_DOMAINS:
        try:
            answer = await resolver.resolve(domain, "MX")
            host = str(min(answer, key=lambda r: r.preference).exchange).rstrip(".")
        except dns.exception.DNSException:
            continue
        try:
            _r, writer = await asyncio.wait_for(asyncio.open_connection(host, 25), timeout=5)
        except (OSError, TimeoutError) as exc:
            last = f"{host}: {type(exc).__name__}"
            continue
        writer.close()
        return True, host
    return False, last


async def _opendns_lookup() -> list[str]:
    resolver = dns.asyncresolver.Resolver(configure=False)
    resolver.nameservers = ["208.67.222.222"]
    resolver.lifetime = 4
    try:
        answer = await resolver.resolve("myip.opendns.com", "A")
    except dns.exception.DNSException:
        return []
    return [str(r) for r in answer]


def _is_public(text: str | None) -> bool:
    if not text:
        return False
    try:
        return ipaddress.ip_address(text).is_global
    except ValueError:
        return False


async def public_addresses(probes: Probes) -> PublicAddresses:
    """Public IPv4 / IPv6: a global address on an interface, else (behind NAT) one DNS lookup."""
    v4, v6 = probes.local_address("4"), probes.local_address("6")
    found4 = v4 if _is_public(v4) else None
    found6 = v6 if _is_public(v6) else None
    how = "interface" if (found4 or found6) else ""
    if found4 is None:
        for value in await probes.dns_lookup_public():
            if _is_public(value):
                found4, how = value, how or "dns"
                break
    return PublicAddresses(found4, found6, how)


async def run_preflight(probes: Probes, state_dir: Path) -> tuple[list[Check], PublicAddresses]:
    checks: list[Check] = []
    # the clock
    now = probes.now()
    ntp = probes.ntp_synchronized()
    if now < EARLIEST_PLAUSIBLE:
        checks.append(
            Check(
                "clock",
                "Clock",
                FAIL,
                "The clock of this machine is far in the past.",
                "Set the time (for example `timedatectl set-ntp true`) and run the checks again.",
            )
        )
    elif ntp is False:
        checks.append(
            Check(
                "clock",
                "Clock",
                WARN,
                "The clock is not kept in step with a time server.",
                "Run `timedatectl set-ntp true`. Mail and certificates both depend on the time.",
            )
        )
    else:
        checks.append(Check("clock", "Clock", OK, "The clock looks right."))
    # disk
    try:
        probe_dir = state_dir if state_dir.exists() else state_dir.parent
        free = probes.disk_free(probe_dir)
    except OSError:
        free = 0
    gib = free / (1 << 30)
    if free < MIN_DISK_FAIL:
        checks.append(
            Check(
                "disk",
                "Disk space",
                FAIL,
                f"Only {gib:.1f} GB free where the mail is kept.",
                "Free some space or move the state directory to a bigger disk.",
            )
        )
    elif free < MIN_DISK_WARN:
        checks.append(
            Check("disk", "Disk space", WARN, f"{gib:.1f} GB free: enough to start, not for long.")
        )
    else:
        checks.append(Check("disk", "Disk space", OK, f"{gib:.0f} GB free."))
    # memory
    ram = probes.ram_total()
    mib = ram // (1 << 20)
    if ram < MIN_RAM_FAIL:
        checks.append(
            Check("ram", "Memory", FAIL, f"{mib} MB of memory.", "At least 1 GB is needed.")
        )
    elif ram < MIN_RAM_WARN:
        checks.append(Check("ram", "Memory", WARN, f"{mib} MB of memory: tight; skip rspamd."))
    else:
        checks.append(Check("ram", "Memory", OK, f"{mib} MB of memory."))
    # docker (there is none to find inside a container)
    if deployment.in_docker():
        checks.append(Check("docker", "Docker", OK, "This server runs in Docker."))
    elif probes.which("docker"):
        checks.append(
            Check("docker", "Docker", OK, "Docker is installed (needed only for rspamd).")
        )
    else:
        checks.append(
            Check(
                "docker",
                "Docker",
                WARN,
                "Docker is not installed. It is needed only for the rspamd spam filter.",
                "Skip rspamd for now, or install Docker (https://docs.docker.com/engine/install/) "
                "and add it later from the admin panel.",
            )
        )
    # outbound port 25
    reached, detail = await probes.connect_25()
    if reached:
        checks.append(
            Check("smtp25", "Sending mail", OK, f"This machine can reach {detail} on port 25.")
        )
    else:
        checks.append(
            Check(
                "smtp25",
                "Sending mail",
                WARN,
                "This machine could not open a connection to a public mail server on port 25.",
                "Many hosting providers block port 25 until you ask them to open it. Mail you "
                "send will not leave until it is open, or until you set an outbound smarthost "
                "later in the panel.",
            )
        )
    # public address
    addresses = await public_addresses(probes)
    if addresses.ipv4 or addresses.ipv6:
        shown = ", ".join(a for a in (addresses.ipv4, addresses.ipv6) if a)
        how = (
            "read from this machine's network"
            if addresses.found_by == "interface"
            else ("found through DNS (this machine is behind NAT)")
        )
        checks.append(Check("address", "Public address", OK, f"{shown}, {how}."))
    else:
        checks.append(
            Check(
                "address",
                "Public address",
                WARN,
                "No public address was found.",
                "Type it in the next step. Behind a router, forward ports 25, 80, 443, 465 and "
                "587 to this machine.",
            )
        )
    return checks, addresses


def blocking(checks: list[Check]) -> list[Check]:
    return [c for c in checks if c.status == FAIL]
