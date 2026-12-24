"""The live DNS checker.

A pure engine: it knows nothing of the web, EAS or EWS, and asks DNS only through an injected
``Resolver`` (tests pass a fake; production passes ``DnsPythonResolver``). It reads the records a
mail domain needs, asks the public resolvers and the zone's own (authoritative) servers, and gives
back plain dataclasses a panel can render: a verdict per record, the answer of each resolver, and
diagnoses in plain words that say what to do.

Everything that comes back from DNS is untrusted: every string is capped in length, and anything
quoted into a diagnosis is stripped of control characters and clipped.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import ipaddress
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import format_datetime
from typing import Protocol

import dkim
import dns.asyncresolver
import dns.exception
import dns.name
import dns.rdatatype
import dns.resolver
import dns.reversename

# --------------------------------------------------------------------------------------------
# Limits and constants

PUBLIC_RESOLVERS: tuple[tuple[str, str], ...] = (
    ("Cloudflare 1.1.1.1", "1.1.1.1"),
    ("Google 8.8.8.8", "8.8.8.8"),
    ("Quad9 9.9.9.9", "9.9.9.9"),
)

MAX_VALUE_CHARS = 4096  # one record's text, strings joined
MAX_VALUES = 24  # records kept from one answer
MAX_CELL_CHARS = 512  # what a panel shows for one value
MAX_QUOTE_CHARS = 80  # DNS text quoted inside a diagnosis
MAX_AUTH_SERVERS = 6
SPF_LOOKUP_LIMIT = 10
SPF_QUERY_BUDGET = 30  # our own cap on the work done while counting
CACHE_SECONDS = 15.0
DEFAULT_CONCURRENCY = 8

OK, PROPAGATING, WRONG, MISSING, UNKNOWN = "ok", "propagating", "wrong", "missing", "unknown"

_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_B64_CHARS = re.compile(r"^[A-Za-z0-9+/=]*$")

# Mail hosts and SPF includes of providers a domain commonly leaves behind.
_PREVIOUS_PROVIDERS: tuple[tuple[str, str], ...] = (
    ("google.com", "Google Workspace / Gmail"),
    ("googlemail.com", "Google Workspace / Gmail"),
    ("outlook.com", "Microsoft 365 / Outlook"),
    ("protection.outlook.com", "Microsoft 365 / Outlook"),
    ("hotmail.com", "Microsoft 365 / Outlook"),
    ("zoho.com", "Zoho Mail"),
    ("zoho.eu", "Zoho Mail"),
    ("fastmail.com", "Fastmail"),
    ("messagingengine.com", "Fastmail"),
    ("icloud.com", "iCloud Mail"),
    ("me.com", "iCloud Mail"),
    ("protonmail.ch", "Proton Mail"),
    ("proton.me", "Proton Mail"),
    ("mailgun.org", "Mailgun"),
    ("sendgrid.net", "SendGrid"),
    ("yahoodns.net", "Yahoo Mail"),
    ("secureserver.net", "GoDaddy mail"),
    ("registrar-servers.com", "Namecheap mail forwarding"),
    ("privateemail.com", "Namecheap Private Email"),
    ("improvmx.com", "ImprovMX"),
    ("mimecast.com", "Mimecast"),
    ("pphosted.com", "Proofpoint"),
)


def _clip(text: str, limit: int = MAX_QUOTE_CHARS) -> str:
    """Untrusted text made safe to quote: no control characters, at most ``limit`` characters."""
    text = _CONTROL.sub("?", text)
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _host(text: str) -> str:
    return text.strip().rstrip(".").lower()


def _provider_of(host: str) -> str | None:
    host = _host(host)
    for suffix, label in _PREVIOUS_PROVIDERS:
        if host == suffix or host.endswith("." + suffix):
            return label
    return None


# --------------------------------------------------------------------------------------------
# Inputs and the injected resolver


@dataclass(frozen=True)
class DomainSpec:
    """A mail domain and the server it must point at (built from the mail_domain row)."""

    name: str
    mail_host: str
    webmail_host: str
    selector: str
    dkim_public_key: str  # base64 of the DER public key, as in p=; a PEM block is accepted too
    ipv4: str | None
    ipv6: str | None
    helo_name: str
    is_primary: bool
    # Optional: with it the checker signs a probe mail and verifies it against the published text.
    dkim_private_key_pem: bytes | None = field(default=None, repr=False)
    # False while inbound authentication is not ready: MX is then shown as "publish last".
    inbound_ready: bool = True

    @property
    def autodiscover_host(self) -> str:
        return f"autodiscover.{self.name}"


@dataclass(frozen=True)
class Answer:
    """One resolver's answer. ``status``: ok, nxdomain, nodata, timeout or error."""

    status: str
    values: tuple[str, ...] = ()  # one text per record; a TXT's strings are joined
    strings: tuple[tuple[str, ...], ...] = ()  # TXT only: the character-strings of each record
    ttl: int | None = None


def answer_values(*values: str, ttl: int | None = 300) -> Answer:
    return Answer("ok", tuple(values), (), ttl)


def answer_txt(*records: str | tuple[str, ...], ttl: int | None = 300) -> Answer:
    """A TXT answer; a record is one string or a tuple of character-strings."""
    parts = tuple((r,) if isinstance(r, str) else tuple(r) for r in records)
    return Answer("ok", tuple("".join(p) for p in parts), parts, ttl)


class Resolver(Protocol):
    async def query(self, server: str, name: str, rdtype: str, *, recursion: bool) -> Answer: ...


class DnsPythonResolver:
    """The real resolver: one question to one named server, dnspython underneath."""

    def __init__(self, timeout: float = 3.0) -> None:
        self._timeout = timeout

    async def query(self, server: str, name: str, rdtype: str, *, recursion: bool) -> Answer:
        resolver = dns.asyncresolver.Resolver(configure=False)
        resolver.nameservers = [server]
        resolver.lifetime = self._timeout
        resolver.timeout = self._timeout
        if not recursion:
            resolver.flags = 0  # no RD bit: an authoritative server answers from its own zone
        try:
            result = await resolver.resolve(name, rdtype, raise_on_no_answer=False)
        except dns.resolver.NXDOMAIN:
            return Answer("nxdomain")
        except (dns.resolver.LifetimeTimeout, dns.exception.Timeout):
            return Answer("timeout")
        except dns.exception.DNSException:
            return Answer("error")
        rrset = result.rrset
        if rrset is None:
            return Answer("nodata")
        values: list[str] = []
        strings: list[tuple[str, ...]] = []
        for rdata in list(rrset)[:MAX_VALUES]:
            raw_strings = getattr(rdata, "strings", None)
            if rrset.rdtype == dns.rdatatype.TXT and raw_strings is not None:
                parts = tuple(s.decode("utf-8", "replace") for s in raw_strings)
                strings.append(parts)
                values.append("".join(parts)[:MAX_VALUE_CHARS])
            else:
                values.append(rdata.to_text()[:MAX_VALUE_CHARS])
        return Answer("ok", tuple(values), tuple(strings), int(rrset.ttl))


# --------------------------------------------------------------------------------------------
# Outputs


@dataclass(frozen=True)
class ExpectedRecord:
    key: str  # stable id: "mx", "spf", "dkim", "ptr:192.0.2.1", ...
    kind: str
    name: str  # without the trailing dot
    rtype: str
    value: str
    why: str
    required: bool = True


@dataclass(frozen=True)
class Cell:
    resolver: str
    server: str
    authoritative: bool
    status: str  # ok, wrong, missing or unknown
    values: tuple[str, ...] = ()
    ttl: int | None = None


@dataclass(frozen=True)
class Diagnosis:
    severity: str  # error, warning or info
    code: str
    text: str  # plain words, saying what to do


@dataclass(frozen=True)
class RecordResult:
    expected: ExpectedRecord
    verdict: str
    cells: tuple[Cell, ...] = ()
    diagnoses: tuple[Diagnosis, ...] = ()
    ttl_left: int | None = None
    publish_last: bool = False


@dataclass(frozen=True)
class ProviderHint:
    name: str
    host_field: str
    long_values: str


@dataclass(frozen=True)
class DomainReport:
    domain: str
    checked_at: float
    records: tuple[RecordResult, ...]
    auth_servers: tuple[str, ...]
    provider: ProviderHint | None
    #: things about the whole check, such as name servers that were ignored
    notes: tuple[Diagnosis, ...] = ()

    @property
    def settled(self) -> bool:
        """True when nothing is left to poll for (a publish-last MX excepted)."""
        return all(
            r.verdict == OK or r.publish_last or not r.expected.required for r in self.records
        )


# --------------------------------------------------------------------------------------------
# Expected records, hints, zone export


def expected_records(spec: DomainSpec) -> list[ExpectedRecord]:
    """What the DNS must say for ``spec``, each with why it is needed. MX comes last."""
    out: list[ExpectedRecord] = []
    name = _host(spec.name)
    mail = _host(spec.mail_host)
    web = _host(spec.webmail_host)
    if spec.is_primary:
        # The server's addresses are published once, at the mail host; every other name leads
        # there by CNAME (and SPF names the mail host), so a move changes one place.
        for host, label in [(mail, "the mail server")]:
            if spec.ipv4:
                out.append(
                    ExpectedRecord(
                        f"a:{host}",
                        "a",
                        host,
                        "A",
                        spec.ipv4,
                        f"Makes the name of {label} point at this server.",
                    )
                )
            if spec.ipv6:
                out.append(
                    ExpectedRecord(
                        f"aaaa:{host}",
                        "aaaa",
                        host,
                        "AAAA",
                        spec.ipv6,
                        f"Makes the name of {label} point at this server over IPv6.",
                    )
                )
        if web != mail:
            out.append(
                ExpectedRecord(
                    "webmail",
                    "webmail",
                    web,
                    "CNAME",
                    mail,
                    "Makes the name of the webmail site lead to the mail server, so the server's "
                    "address is set in one place.",
                )
            )
    ips = [ip for ip in (spec.ipv4, spec.ipv6) if ip]
    out.append(_spf_expected(spec, name, ips))
    out.append(
        ExpectedRecord(
            "dkim",
            "dkim",
            f"{spec.selector}._domainkey.{name}",
            "TXT",
            f"v=DKIM1; k=rsa; p={_normalise_key(spec.dkim_public_key)}",
            "Lets other mail systems check that mail from this domain was signed by this server.",
        )
    )
    out.append(
        ExpectedRecord(
            "dmarc",
            "dmarc",
            f"_dmarc.{name}",
            "TXT",
            "v=DMARC1; p=none",
            "Tells other mail systems what to do with mail that fails the SPF and DKIM checks.",
        )
    )
    out.append(
        ExpectedRecord(
            "autodiscover",
            "autodiscover",
            spec.autodiscover_host,
            "CNAME",
            mail,
            "Lets phones and mail programs find the server from just an address and a password.",
        )
    )
    if spec.is_primary:
        for ip in ips:
            out.append(
                ExpectedRecord(
                    f"ptr:{ip}",
                    "ptr",
                    dns.reversename.from_address(ip).to_text().rstrip("."),
                    "PTR",
                    _host(spec.helo_name),
                    "The reverse name of the server's address. Big mail providers reject mail "
                    "from a server whose address does not name it back. It is set at whoever "
                    "provides the server's IP address, not at the DNS host.",
                )
            )
        out.append(
            ExpectedRecord(
                "caa",
                "caa",
                name,
                "CAA",
                '0 issue "letsencrypt.org"',
                "Optional. If the domain has CAA records at all, one must allow Let's Encrypt "
                "or the free certificates cannot be issued.",
                required=False,
            )
        )
    out.append(
        ExpectedRecord(
            "mx",
            "mx",
            name,
            "MX",
            f"10 {mail}",
            "Tells the world where to deliver mail for this domain. Publish it last, once "
            "everything else is right, because it moves your incoming mail.",
        )
    )
    return out


def _spf_expected(spec: DomainSpec, name: str, ips: list[str]) -> ExpectedRecord:
    # ``a:`` names the mail host rather than its addresses: the A / AAAA records of the mail host
    # stay the one place an address is written. (A record listing the addresses still passes.)
    return ExpectedRecord(
        "spf",
        "spf",
        name,
        "TXT",
        f"v=spf1 a:{_host(spec.mail_host)} -all",
        "Lists the servers allowed to send mail for this domain; everything else is refused.",
    )


def _normalise_key(key: str) -> str:
    lines = [ln for ln in key.strip().splitlines() if not ln.startswith("-----")]
    return re.sub(r"\s+", "", "".join(lines))


def provider_hint(ns_hosts: list[str]) -> ProviderHint | None:
    """What to know when entering records at the DNS host the NS records point at."""
    hosts = [_host(h) for h in ns_hosts]

    def has(*suffixes: str) -> bool:
        return any(h == s or h.endswith("." + s) for h in hosts for s in suffixes)

    if not hosts:
        return None
    if has("registrar-servers.com"):
        return ProviderHint(
            "Namecheap",
            'Host: type the name without the domain, and "@" for the bare domain.',
            "Paste the whole value; Namecheap splits long TXT values itself. No quotes.",
        )
    if has("cloudflare.com"):
        return ProviderHint(
            "Cloudflare",
            'Name: "@" for the bare domain, otherwise the name without the domain. For the mail '
            "host's A record set the cloud to grey (DNS only), never orange (proxied).",
            "Paste the whole value without quotes; Cloudflare splits long TXT values itself.",
        )
    if has("domaincontrol.com"):
        return ProviderHint(
            "GoDaddy",
            'Host: "@" for the bare domain, otherwise the name without the domain.',
            "Paste the whole value without quotes.",
        )
    if has("awsdns-00.com", "awsdns-00.net", "awsdns-00.org", "awsdns-00.co.uk") or any(
        "awsdns" in h for h in hosts
    ):
        return ProviderHint(
            "Amazon Route 53",
            "Record name: the full name, or empty for the bare domain.",
            "TXT values go inside double quotes, and anything longer than 255 characters must "
            'be split into several quoted pieces on one line: "first 255" "the rest".',
        )
    if has("hetzner.com", "hetzner.de", "first-ns.de", "second-ns.de", "your-server.de"):
        return ProviderHint(
            "Hetzner",
            'Name: "@" for the bare domain, otherwise the name without the domain.',
            "Paste the whole value. If this check later says the value was cut at 255 "
            "characters, enter it as several quoted pieces of at most 255.",
        )
    return ProviderHint(
        "your DNS host",
        'Most DNS hosts want the name without the domain (an "@" or empty for the bare '
        "domain). If the checker says the name is doubled, you typed the full name.",
        "Paste the whole value. If it is cut at 255 characters, split it into quoted pieces.",
    )


def bind_zone(records: list[ExpectedRecord], origin: str, ttl: int = 3600) -> str:
    """A BIND zone fragment: names absolute, TXT split into 255-character pieces."""
    lines = [f"; Records for {origin}, made by the DNS checker", f"$ORIGIN {_host(origin)}."]
    for rec in records:
        if not rec.required and rec.kind == "caa":
            lines.append(f"; optional: {rec.why}")
        name = f"{_host(rec.name)}."
        if rec.rtype == "TXT":
            chunks = [rec.value[i : i + 255] for i in range(0, len(rec.value), 255)] or [""]
            data = " ".join('"' + c.replace("\\", "\\\\").replace('"', '\\"') + '"' for c in chunks)
        elif rec.rtype in ("CNAME", "PTR"):
            data = f"{_host(rec.value)}."
        elif rec.rtype == "MX":
            pref, host = rec.value.split(None, 1)
            data = f"{pref} {_host(host)}."
        else:
            data = rec.value
        lines.append(f"{name}\t{ttl}\tIN\t{rec.rtype}\t{data}")
    return "\n".join(lines) + "\n"


def first_difference(expected: str, found: str) -> str:
    """Where two long values first differ, quoted with a little context."""
    index = next(
        (i for i, (a, b) in enumerate(zip(expected, found, strict=False)) if a != b),
        min(len(expected), len(found)),
    )
    lo = max(0, index - 6)
    want = _clip(expected[lo : index + 8], 40)
    got = _clip(found[lo : index + 8], 40)
    return (
        f'The first difference is at character {index + 1}: it should read "...{want}" '
        f'but reads "...{got}".'
    )


# --------------------------------------------------------------------------------------------
# The engine


@dataclass
class _Run:
    spec: DomainSpec
    tasks: dict[object, asyncio.Future] = field(default_factory=dict)  # type: ignore[type-arg]
    #: name servers left out because their address is not globally routable: (host, address)
    skipped: dict[tuple[str, str], None] = field(default_factory=dict)


@dataclass
class _Eval:
    ok: bool
    diagnoses: list[Diagnosis] = field(default_factory=list)


@dataclass
class _SpfState:
    ips: list[ipaddress.IPv4Address | ipaddress.IPv6Address]
    lookups: int = 0
    queries: int = 0
    authorised: set[str] = field(default_factory=set)
    includes: list[str] = field(default_factory=list)
    has_all: bool = False
    plus_all: bool = False
    truncated: bool = False
    broken_includes: list[str] = field(default_factory=list)
    has_ptr: bool = False


class DnsChecker:
    """Runs the checks for a domain. One instance per process: it holds the 15 s cache."""

    def __init__(
        self,
        resolver: Resolver,
        *,
        public_resolvers: tuple[tuple[str, str], ...] = PUBLIC_RESOLVERS,
        concurrency: int = DEFAULT_CONCURRENCY,
        cache_seconds: float = CACHE_SECONDS,
        query_timeout: float = 6.0,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self._resolver = resolver
        self._public = public_resolvers
        self._sem = asyncio.Semaphore(concurrency)
        self._cache_seconds = cache_seconds
        self._query_timeout = query_timeout
        self._clock = clock
        self._wall = wall_clock
        self._cache: dict[str, tuple[DomainSpec, float, DomainReport]] = {}
        self._inflight: dict[str, asyncio.Future[DomainReport]] = {}

    # -- public ------------------------------------------------------------------------------

    async def check(self, spec: DomainSpec, *, force: bool = False) -> DomainReport:
        """The report for ``spec``; the same domain asked twice within 15 s shares one run."""
        key = _host(spec.name)
        cached = self._cache.get(key)
        if (
            not force
            and cached
            and cached[0] == spec
            and self._clock() - cached[1] < self._cache_seconds
        ):
            return cached[2]
        pending = self._inflight.get(key)
        if pending is not None and not force:
            return await asyncio.shield(pending)
        task = asyncio.ensure_future(self._run_check(spec))
        self._inflight[key] = task
        try:
            report = await asyncio.shield(task)
        finally:
            if self._inflight.get(key) is task and task.done():
                del self._inflight[key]
        self._cache[key] = (spec, self._clock(), report)
        return report

    async def _run_check(self, spec: DomainSpec) -> DomainReport:
        run = _Run(spec)
        records = expected_records(spec)
        results = await asyncio.gather(*(self._check_record(run, rec) for rec in records))
        auth = await self._zone_servers(run, _host(spec.name))
        ns_hosts = list(dict.fromkeys(host for host, _ip in auth))
        return DomainReport(
            domain=_host(spec.name),
            checked_at=self._wall(),
            records=tuple(results),
            auth_servers=tuple(f"{host} ({ip})" for host, ip in auth),
            provider=provider_hint(ns_hosts),
            notes=_skipped_notes(run),
        )

    # -- plumbing ----------------------------------------------------------------------------

    def _once[T](self, run: _Run, key: object, factory: Callable[[], Awaitable[T]]) -> Awaitable[T]:
        task = run.tasks.get(key)
        if task is None:
            task = asyncio.ensure_future(factory())
            run.tasks[key] = task
        return task

    async def _q(self, server: str, name: str, rdtype: str, *, recursion: bool) -> Answer:
        async with self._sem:
            try:
                answer = await asyncio.wait_for(
                    self._resolver.query(server, name, rdtype, recursion=recursion),
                    self._query_timeout,
                )
            except TimeoutError:
                return Answer("timeout")
            except Exception:
                return Answer("error")
        return _capped(answer)

    async def _recurse(self, run: _Run, name: str, rdtype: str) -> Answer:
        """Ask the public resolvers in turn until one gives an answer that is not a timeout."""

        async def go() -> Answer:
            last = Answer("timeout")
            for _label, ip in self._public:
                answer = await self._q(ip, name, rdtype, recursion=True)
                if answer.status not in ("timeout", "error"):
                    return answer
                last = answer
            return last

        return await self._once(run, ("rec", name.lower(), rdtype), go)

    async def _zone_servers(self, run: _Run, name: str) -> list[tuple[str, str]]:
        """The authoritative servers of the zone ``name`` lives in: (host, ip) pairs."""

        async def go() -> list[tuple[str, str]]:
            labels = name.split(".")
            for i in range(len(labels) - 1):
                candidate = ".".join(labels[i:])
                answer = await self._recurse(run, candidate, "NS")
                hosts = [_host(v) for v in answer.values if _valid_host(_host(v))]
                if answer.status == "ok" and hosts:
                    hosts = hosts[:MAX_AUTH_SERVERS]
                    found: list[tuple[str, str]] = []
                    answers = await asyncio.gather(*(self._recurse(run, h, "A") for h in hosts))
                    for host, ans in zip(hosts, answers, strict=True):
                        for v in ans.values[:2]:
                            if not _is_ip(v):
                                continue
                            if not_globally_routable(v):
                                run.skipped[(host, v)] = None  # never queried
                                continue
                            found.append((host, v))
                    return found
            return []

        return await self._once(run, ("zone", name), go)

    # -- one record --------------------------------------------------------------------------

    async def _check_record(self, run: _Run, rec: ExpectedRecord) -> RecordResult:
        spec = run.spec
        targets: list[tuple[str, str, bool]] = []  # label, ip, authoritative
        if rec.kind != "ptr":
            for host, ip in await self._zone_servers(run, rec.name):
                targets.append((f"{host} (authoritative)", ip, True))
        for label, ip in self._public:
            targets.append((label, ip, False))
        answers = await asyncio.gather(
            *(self._fetch(run, rec, ip, recursion=not auth) for _l, ip, auth in targets)
        )
        evals: dict[tuple[str, ...], _Eval] = {}
        cells: list[Cell] = []
        diag_auth: list[Diagnosis] = []
        diag_pub: list[Diagnosis] = []
        for (label, ip, auth), ans in zip(targets, answers, strict=True):
            if ans.status in ("timeout", "error"):
                cells.append(Cell(label, ip, auth, UNKNOWN, (), None))
                continue
            if ans.status != "ok" or not ans.values:
                if rec.kind == "caa":
                    cells.append(Cell(label, ip, auth, OK, (), ans.ttl))
                else:
                    cells.append(Cell(label, ip, auth, MISSING, (), ans.ttl))
                continue
            key = tuple(sorted(ans.values))
            if key not in evals:
                evals[key] = await self._evaluate(run, rec, ans)
            ev = evals[key]
            cells.append(
                Cell(
                    label,
                    ip,
                    auth,
                    OK if ev.ok else WRONG,
                    tuple(_clip(v, MAX_CELL_CHARS) for v in ans.values),
                    ans.ttl,
                )
            )
            (diag_auth if auth else diag_pub).extend(ev.diagnoses)
        verdict, ttl_left = _verdict(cells)
        has_auth_view = any(c.authoritative and c.status != UNKNOWN for c in cells)
        diagnoses = _dedupe(diag_auth if has_auth_view else diag_pub)
        if verdict == MISSING:
            diagnoses = _dedupe(diagnoses + await self._missing_diagnoses(run, rec))
        if verdict == UNKNOWN:
            diagnoses.append(
                Diagnosis(
                    "warning",
                    "timeout",
                    "No DNS server answered in time. Check again in a moment; if it keeps "
                    "happening, the DNS host may be down.",
                )
            )
        if run.skipped and rec.kind != "ptr" and not any(auth for _l, _i, auth in targets):
            diagnoses.extend(_skipped_notes(run))
        publish_last = rec.kind == "mx" and not spec.inbound_ready and verdict != OK
        return RecordResult(rec, verdict, tuple(cells), tuple(diagnoses), ttl_left, publish_last)

    async def _fetch(self, run: _Run, rec: ExpectedRecord, ip: str, *, recursion: bool) -> Answer:
        if rec.kind in ("autodiscover", "webmail"):
            answer = await self._q(ip, rec.name, "CNAME", recursion=recursion)
            if answer.status == "ok" and answer.values:
                return answer
            alt = await self._q(ip, rec.name, "A", recursion=recursion)
            if alt.status == "nodata":  # an IPv6-only name: its AAAA records
                alt = await self._q(ip, rec.name, "AAAA", recursion=recursion)
            return alt if alt.status != "nodata" or answer.status == "nodata" else answer
        return await self._q(ip, rec.name, rec.rtype, recursion=recursion)

    async def _missing_diagnoses(self, run: _Run, rec: ExpectedRecord) -> list[Diagnosis]:
        spec = run.spec
        out = [
            Diagnosis(
                "error",
                "missing",
                f"No {rec.rtype} record was found at {rec.name}. Add it at your DNS host "
                f"(copy the value from the panel).",
            )
        ]
        # The classic slip: the full name typed into a host field that adds the domain itself.
        doubled = f"{rec.name}.{_host(spec.name)}"
        servers = await self._zone_servers(run, _host(spec.name))
        server = servers[0][1] if servers else self._public[0][1]
        rtype = "A" if rec.kind in ("autodiscover", "webmail") else rec.rtype
        if rec.kind in ("ptr", "caa"):
            return out
        ans = await self._q(server, doubled, rtype, recursion=not servers)
        if ans.status == "ok" and ans.values:
            host_part = (
                rec.name.removesuffix("." + _host(spec.name)) if rec.name != spec.name else "@"
            )
            out.append(
                Diagnosis(
                    "error",
                    "doubled-name",
                    f"The record exists, but at {_clip(doubled)}: your DNS host added the "
                    f'domain a second time. In its host/name field enter only "{host_part}", '
                    f"not the full name, then delete the wrong one.",
                )
            )
        return out

    # -- evaluation, by kind -------------------------------------------------------------------

    async def _evaluate(self, run: _Run, rec: ExpectedRecord, ans: Answer) -> _Eval:
        spec = run.spec
        kind = rec.kind
        if kind in ("a", "aaaa"):
            return _eval_address(rec, ans)
        if kind == "mx":
            return await self._eval_mx(run, rec, ans)
        if kind == "spf":
            return await self._eval_spf(run, rec, ans)
        if kind == "dkim":
            return await self._eval_dkim(spec, rec, ans)
        if kind == "dmarc":
            return await self._eval_dmarc(run, rec, ans)
        if kind in ("autodiscover", "webmail"):
            return _eval_alias(spec, rec, ans)
        if kind == "ptr":
            return await self._eval_ptr(run, rec, ans)
        if kind == "caa":
            return _eval_caa(ans)
        return _Eval(set(map(_norm_cmp, ans.values)) == {_norm_cmp(rec.value)})

    async def _eval_mx(self, run: _Run, rec: ExpectedRecord, ans: Answer) -> _Eval:
        mail = _host(run.spec.mail_host)
        hosts: list[str] = []
        for v in ans.values:
            bits = v.split()
            hosts.append(_host(bits[-1]) if bits else "")
        diags: list[Diagnosis] = []
        ours = [h for h in hosts if h == mail]
        others = [h for h in hosts if h != mail]
        for h in dict.fromkeys(others):
            label = _provider_of(h)
            if label:
                diags.append(
                    Diagnosis(
                        "error",
                        "old-provider-mx",
                        f"An MX record still points at {_clip(h)}, which belongs to a previous "
                        f"mail provider ({label}). While it is there some mail still goes "
                        f"there. Delete it once you are ready to move.",
                    )
                )
            else:
                diags.append(
                    Diagnosis(
                        "error",
                        "foreign-mx",
                        f"An MX record points at {_clip(h)}, not at {mail}. Mail for this "
                        f"domain is delivered there instead. Replace it with the MX record "
                        f"shown above.",
                    )
                )
        cname_answers = await asyncio.gather(
            *(self._recurse(run, h, "CNAME") for h in dict.fromkeys(hosts) if _valid_host(h))
        )
        if any(a.status == "ok" and a.values for a in cname_answers):
            diags.append(
                Diagnosis(
                    "error",
                    "mx-cname",
                    "An MX record points at a name that is itself a CNAME. Mail systems may "
                    "refuse that. Point the MX at the mail server's own name (it must have an "
                    "A record, not a CNAME).",
                )
            )
        if ours and others:
            diags.append(
                Diagnosis(
                    "warning",
                    "mx-mixed",
                    "Mail is split between this server and others. Delete the other MX records "
                    "when the move is done.",
                )
            )
        return _Eval(bool(ours) and not others and not diags, diags)

    async def _eval_spf(self, run: _Run, rec: ExpectedRecord, ans: Answer) -> _Eval:
        spec = run.spec
        spf = [v for v in ans.values if re.match(r"(?i)v=spf1(\s|$)", v)]
        diags: list[Diagnosis] = []
        if not spf:
            return _Eval(
                False,
                [
                    Diagnosis(
                        "error",
                        "spf-absent",
                        "The domain has a TXT record but none of them is an SPF record (it "
                        "must start with v=spf1). Add the SPF record shown above.",
                    )
                ],
            )
        if len(spf) > 1:
            return _Eval(
                False,
                [
                    Diagnosis(
                        "error",
                        "spf-two",
                        f"There are {len(spf)} SPF records. A domain may have only one, and "
                        f"with two, SPF fails for everyone. Merge them into one (keep "
                        f"a:{_host(spec.mail_host)}) and delete the other.",
                    )
                ],
            )
        text = spf[0]
        if text.strip().lower() == rec.value.lower():
            return _Eval(True)
        ips = [ipaddress.ip_address(ip) for ip in (spec.ipv4, spec.ipv6) if ip]
        state = _SpfState(ips)
        await self._spf_walk(run, _host(spec.name), text, state, 0)
        if state.plus_all:
            diags.append(
                Diagnosis(
                    "error",
                    "spf-plus-all",
                    "The SPF record ends in +all (or a bare all), which allows anybody in the "
                    "world to send as this domain. Change the ending to -all.",
                )
            )
        for ip in ips:
            if str(ip) not in state.authorised and not state.plus_all:
                diags.append(
                    Diagnosis(
                        "error",
                        "spf-ip-missing",
                        f"The SPF record does not authorise this server's address {ip}, so "
                        f"mail sent from here will fail SPF. Add "
                        f'"ip{ip.version}:{ip}" before the final all.',
                    )
                )
        if state.lookups > SPF_LOOKUP_LIMIT:
            diags.append(
                Diagnosis(
                    "error",
                    "spf-too-many-lookups",
                    f"The SPF record causes {state.lookups} DNS lookups; the limit is "
                    f"{SPF_LOOKUP_LIMIT} and above it SPF fails outright. Remove includes you "
                    f"no longer use (old mail providers first).",
                )
            )
        elif state.truncated:
            diags.append(
                Diagnosis(
                    "warning",
                    "spf-complex",
                    "The SPF record is too deep to count completely. If mail fails SPF, "
                    "remove includes you no longer use.",
                )
            )
        for inc in state.broken_includes:
            diags.append(
                Diagnosis(
                    "error",
                    "spf-broken-include",
                    f"The SPF record includes {_clip(inc)}, which has no SPF record. That "
                    f"makes the whole record invalid. Remove the include.",
                )
            )
        for inc in dict.fromkeys(state.includes):
            label = _provider_of(inc)
            if label:
                diags.append(
                    Diagnosis(
                        "warning",
                        "spf-old-provider",
                        f"The SPF record still includes {_clip(inc)} ({label}), a previous "
                        f"provider. If you no longer send through them, remove it: it lets "
                        f"them (and anyone who gets into their service) send as you.",
                    )
                )
        if not state.has_all and "redirect=" not in text.lower():
            diags.append(
                Diagnosis(
                    "warning",
                    "spf-no-all",
                    "The SPF record has no ending (-all or ~all), so it does not say what to "
                    "do with other senders. Add -all at the end.",
                )
            )
        ok = not any(d.severity == "error" for d in diags)
        return _Eval(ok, diags)

    async def _spf_walk(
        self, run: _Run, domain: str, text: str, state: _SpfState, depth: int
    ) -> None:
        for raw in text.split()[1:]:
            term = raw
            qualifier = "+"
            if term[:1] in "+-~?":
                qualifier, term = term[0], term[1:]
            low = term.lower()
            head, sep, arg = low.partition(":")
            if "=" in low and (":" not in low or low.index("=") < low.index(":")):
                mod, _, target = low.partition("=")
                if mod == "redirect" and "%" not in target and _valid_host(target):
                    state.lookups += 1
                    await self._spf_include(run, target, state, depth, redirect=True)
                continue
            if low == "all":
                if depth == 0:
                    state.has_all = True
                    state.plus_all = state.plus_all or qualifier == "+"
                continue
            if head in ("ip4", "ip6"):
                if qualifier == "+":
                    self._spf_match_net(arg, state)
                continue
            if head == "include" or head.startswith("include"):
                target = arg
                state.lookups += 1
                state.includes.append(target)
                if "%" in target or not _valid_host(target):
                    continue
                await self._spf_include(run, target, state, depth, redirect=False)
                continue
            base = re.split(r"[:/]", low)[0]
            if base in ("a", "mx"):
                state.lookups += 1
                if qualifier != "+" or state.queries >= SPF_QUERY_BUDGET:
                    state.truncated = state.truncated or state.queries >= SPF_QUERY_BUDGET
                    continue
                target_domain, v4len, v6len = _a_mx_args(low, domain)
                if "%" in target_domain or not _valid_host(target_domain):
                    continue
                await self._spf_a_mx(run, base, target_domain, v4len, v6len, state)
                continue
            if base in ("ptr", "exists"):
                state.lookups += 1
                state.has_ptr = state.has_ptr or base == "ptr"

    async def _spf_include(
        self, run: _Run, target: str, state: _SpfState, depth: int, *, redirect: bool
    ) -> None:
        if depth >= 6 or state.queries >= SPF_QUERY_BUDGET:
            state.truncated = True
            return
        state.queries += 1
        ans = await self._recurse(run, target, "TXT")
        recs = [v for v in ans.values if re.match(r"(?i)v=spf1(\s|$)", v)]
        if len(recs) != 1:
            if ans.status in ("ok", "nodata", "nxdomain"):
                state.broken_includes.append(target)
            return
        await self._spf_walk(run, target, recs[0], state, depth + 1)

    async def _spf_a_mx(
        self, run: _Run, base: str, domain: str, v4len: int, v6len: int, state: _SpfState
    ) -> None:
        hosts = [domain]
        if base == "mx":
            state.queries += 1
            ans = await self._recurse(run, domain, "MX")
            hosts = [_host(v.split()[-1]) for v in ans.values[:5] if v.split()]
        for host in hosts:
            if not _valid_host(host) or state.queries >= SPF_QUERY_BUDGET:
                state.truncated = True
                continue
            for rtype, plen in (("A", v4len), ("AAAA", v6len)):
                state.queries += 1
                ans = await self._recurse(run, host, rtype)
                for v in ans.values:
                    self._spf_match_net(f"{v}/{plen}", state)

    @staticmethod
    def _spf_match_net(arg: str, state: _SpfState) -> None:
        try:
            net = ipaddress.ip_network(arg, strict=False)
        except ValueError:
            return
        for ip in state.ips:
            if ip.version == net.version and ip in net:
                state.authorised.add(str(ip))

    async def _eval_dkim(self, spec: DomainSpec, rec: ExpectedRecord, ans: Answer) -> _Eval:
        recs = [
            v for v in ans.values if "p=" in v.replace(" ", "").lower() or v.startswith("v=DKIM1")
        ]
        if not recs:
            return _Eval(
                False,
                [
                    Diagnosis(
                        "error",
                        "dkim-absent",
                        "A TXT record exists at the DKIM name but it holds no DKIM key (no "
                        "p= part). Replace its value with the one shown above.",
                    )
                ],
            )
        if len(recs) > 1:
            return _Eval(
                False,
                [
                    Diagnosis(
                        "error",
                        "dkim-two",
                        "There is more than one TXT record at the DKIM name. Keep only the "
                        "one shown above and delete the others.",
                    )
                ],
            )
        text = recs[0]
        expected_p = _normalise_key(spec.dkim_public_key)
        tags = _dkim_tags(text)
        raw_p = tags.get("p")
        if raw_p is None:
            return _Eval(
                False,
                [
                    Diagnosis(
                        "error",
                        "dkim-no-p",
                        "The DKIM record has no p= key. Use the value shown above.",
                    )
                ],
            )
        diags: list[Diagnosis] = []
        stray = sorted(
            {
                label
                for ch, label in (('"', "quotation marks"), ("\\", "backslashes"))
                if ch in raw_p
            }
            | ({"spaces"} if re.search(r"\s", raw_p) else set())
        )
        cleaned = re.sub(r'["\\\s]', "", raw_p)
        if cleaned == "":
            return _Eval(
                False,
                [
                    Diagnosis(
                        "error",
                        "dkim-revoked",
                        "The DKIM record has an empty p=, which means the key is revoked. "
                        "Replace the record with the value shown above.",
                    )
                ],
            )
        if stray:
            diags.append(
                Diagnosis(
                    "error",
                    "dkim-stray",
                    f"The key contains stray {', '.join(stray)} (usually pasted in with the "
                    f"value). Paste the value again without any of them"
                    f"{'' if cleaned != expected_p else '; apart from that the key is correct'}.",
                )
            )
        if not _B64_CHARS.match(cleaned):
            diags.append(
                Diagnosis(
                    "error",
                    "dkim-bad-chars",
                    "The key contains characters that cannot be part of a key. Paste the "
                    "value again exactly as shown above.",
                )
            )
        same = _same_key(cleaned, expected_p)
        if same and not diags:
            if spec.dkim_private_key_pem is not None:
                good, why = await asyncio.to_thread(_sign_then_verify, spec, text)
                if not good:
                    diags.append(
                        Diagnosis(
                            "error",
                            "dkim-verify",
                            f"The key matches, but a test mail signed with it did not verify "
                            f"against the published record ({_clip(why)}). Re-enter the value "
                            f"exactly as shown above.",
                        )
                    )
            return _Eval(not diags, diags)
        if not same and not stray:
            if expected_p.startswith(cleaned):
                diags.append(
                    Diagnosis(
                        "error",
                        "dkim-truncated",
                        f"The key is cut short after {len(cleaned)} characters (of "
                        f"{len(expected_p)}). Many DNS hosts cut a value at 255 characters: "
                        f"enter it as several quoted pieces of at most 255 characters, or "
                        f"use the host's zone-file import with the BIND export from the panel.",
                    )
                )
            else:
                diags.append(
                    Diagnosis(
                        "error",
                        "dkim-different",
                        "The published key is not this server's key. "
                        + first_difference(expected_p, cleaned)
                        + " Copy the value from the panel again.",
                    )
                )
        elif not same and stray:
            diags.append(
                Diagnosis(
                    "error",
                    "dkim-different",
                    "Even without the stray characters the key differs from this server's key. "
                    + first_difference(expected_p, cleaned),
                )
            )
        return _Eval(False, diags)

    async def _eval_dmarc(self, run: _Run, rec: ExpectedRecord, ans: Answer) -> _Eval:
        # (only "DMARC1" itself is exact: RFC 7489 section 6.4, as incoming mail is judged)
        recs = [v for v in ans.values if re.match(r"\s*[vV]\s*=\s*DMARC1", v)]
        if not recs:
            return _Eval(
                False,
                [
                    Diagnosis(
                        "error",
                        "dmarc-absent",
                        "A TXT record exists at _dmarc but it is not a DMARC record (it must "
                        "start with v=DMARC1). Replace it with the value shown above.",
                    )
                ],
            )
        if len(recs) > 1:
            return _Eval(
                False,
                [
                    Diagnosis(
                        "error",
                        "dmarc-two",
                        "There are two DMARC records, which makes both invalid. Keep one.",
                    )
                ],
            )
        tags = _dkim_tags(recs[0])
        policy = tags.get("p", "").lower()
        if policy not in ("none", "quarantine", "reject"):
            return _Eval(
                False,
                [
                    Diagnosis(
                        "error",
                        "dmarc-policy",
                        "The DMARC record has no valid policy. It needs p=none (or quarantine, "
                        'or reject). Use "v=DMARC1; p=none" to begin with.',
                    )
                ],
            )
        diags: list[Diagnosis] = []
        domain = _host(run.spec.name)
        for dest in re.findall(r"mailto:([^,;\s]+)", tags.get("rua", ""), flags=re.I)[:3]:
            addr_domain = _host(dest.rpartition("@")[2])
            if not addr_domain or not _valid_host(addr_domain):
                continue
            if addr_domain == domain or addr_domain.endswith("." + domain):
                continue
            auth = await self._recurse(run, f"{domain}._report._dmarc.{addr_domain}", "TXT")
            if not any(v.lower().startswith("v=dmarc1") for v in auth.values):
                diags.append(
                    Diagnosis(
                        "warning",
                        "dmarc-rua-external",
                        f"DMARC reports are to be sent to {_clip(addr_domain)}, outside this "
                        f"domain, but that domain has not authorised it (a TXT record at "
                        f"{_clip(domain)}._report._dmarc.{_clip(addr_domain)} saying "
                        f"v=DMARC1). Without it the reports are dropped. Ask the owner of "
                        f"that domain, or use an address in this domain.",
                    )
                )
        return _Eval(True, diags)

    async def _eval_ptr(self, run: _Run, rec: ExpectedRecord, ans: Answer) -> _Eval:
        helo = _host(run.spec.helo_name)
        ip = rec.key.split(":", 1)[1]
        names = [_host(v) for v in ans.values]
        if helo not in names:
            shown = ", ".join(_clip(n) for n in names[:3])
            return _Eval(
                False,
                [
                    Diagnosis(
                        "error",
                        "ptr-wrong",
                        f"The reverse name of {ip} is {shown}, not {helo}. Ask whoever "
                        f"provides this IP address (your hosting company, usually in its "
                        f'control panel under "reverse DNS") to set it to {helo}.',
                    )
                ],
            )
        rtype = "AAAA" if ":" in ip else "A"
        fwd = await self._recurse(run, helo, rtype)
        confirmed = any(_same_ip(v, ip) for v in fwd.values)
        if not confirmed:
            return _Eval(
                False,
                [
                    Diagnosis(
                        "error",
                        "ptr-unconfirmed",
                        f"{ip} names back {helo}, but {helo} does not point at {ip}. Mail "
                        f"providers check both ways. Add a {rtype} record for {helo} pointing "
                        f"at {ip}.",
                    )
                ],
            )
        return _Eval(True)


# --------------------------------------------------------------------------------------------
# Helpers for evaluation


def _capped(answer: Answer) -> Answer:
    values = tuple(v[:MAX_VALUE_CHARS] for v in answer.values[:MAX_VALUES])
    strings = tuple(tuple(s[:MAX_VALUE_CHARS] for s in p[:64]) for p in answer.strings[:MAX_VALUES])
    return Answer(answer.status, values, strings, answer.ttl)


def _valid_host(name: str) -> bool:
    return bool(
        re.fullmatch(r"(?:[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?\.)+[a-z0-9-]{1,63}", name)
    )


#: Addresses a name server of someone else's zone must not have for us to ask it. Documentation
#: ranges (192.0.2.0/24 and the like) are not in the list: they route nowhere, but are not internal.
_INTERNAL_NETWORKS = tuple(
    ipaddress.ip_network(n)
    for n in (
        "0.0.0.0/8",
        "10.0.0.0/8",
        "100.64.0.0/10",
        "127.0.0.0/8",
        "169.254.0.0/16",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "224.0.0.0/4",
        "240.0.0.0/4",
        "::/128",
        "::1/128",
        "fc00::/7",
        "fe80::/10",
        "ff00::/8",
    )
)


def not_globally_routable(text: str) -> bool:
    """True for a loopback, private, link-local, shared (CGNAT), multicast, unspecified or
    reserved address (also when written as an IPv4-mapped IPv6 address)."""
    try:
        addr = ipaddress.ip_address(text)
    except ValueError:
        return True
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return any(addr in net for net in _INTERNAL_NETWORKS if net.version == addr.version)


def _skipped_notes(run: _Run) -> tuple[Diagnosis, ...]:
    if not run.skipped:
        return ()
    shown = ", ".join(f"{_clip(host)} ({ip})" for host, ip in list(run.skipped)[:4])
    return (
        Diagnosis(
            "warning",
            "ns_not_routable",
            f"The domain's name servers list {shown}, which points to a private or local "
            "address that only this box could reach. It was ignored. Ask the DNS host for "
            "the real name servers of the zone, or check that the domain's delegation is yours.",
        ),
    )


def _is_ip(text: str) -> bool:
    try:
        ipaddress.ip_address(text)
    except ValueError:
        return False
    return True


def _same_ip(a: str, b: str) -> bool:
    try:
        return ipaddress.ip_address(a) == ipaddress.ip_address(b)
    except ValueError:
        return False


def _norm_cmp(text: str) -> str:
    return " ".join(text.split()).lower().rstrip(".")


def _dedupe(diags: list[Diagnosis]) -> list[Diagnosis]:
    seen: dict[tuple[str, str], Diagnosis] = {}
    for d in diags:
        seen.setdefault((d.code, d.text), d)
    return list(seen.values())


def _verdict(cells: list[Cell]) -> tuple[str, int | None]:
    auth = [c for c in cells if c.authoritative and c.status != UNKNOWN]
    pub = [c for c in cells if not c.authoritative and c.status != UNKNOWN]
    if auth:
        if all(c.status == OK for c in auth):
            stale = [c for c in pub if c.status != OK]
            if stale:
                ttls = [c.ttl for c in stale if c.ttl is not None]
                return PROPAGATING, (max(ttls) if ttls else None)
            return OK, None
        return (WRONG if any(c.status == WRONG for c in auth) else MISSING), None
    if not pub:
        return UNKNOWN, None
    ok = [c for c in pub if c.status == OK]
    if len(ok) == len(pub):
        return OK, None
    if ok:
        ttls = [c.ttl for c in pub if c.status != OK and c.ttl is not None]
        return PROPAGATING, (max(ttls) if ttls else None)
    return (WRONG if any(c.status == WRONG for c in pub) else MISSING), None


def _eval_address(rec: ExpectedRecord, ans: Answer) -> _Eval:
    found = [v for v in ans.values if _is_ip(v)]
    if found and all(_same_ip(v, rec.value) for v in found):
        return _Eval(True)
    shown = ", ".join(_clip(v, 45) for v in ans.values[:3])
    return _Eval(
        False,
        [
            Diagnosis(
                "error",
                "address-wrong",
                f"{rec.name} points at {shown}, not at this server ({rec.value}). Change the "
                f"{rec.rtype} record to {rec.value} and remove any others at that name.",
            )
        ],
    )


def _eval_alias(spec: DomainSpec, rec: ExpectedRecord, ans: Answer) -> _Eval:
    """A name that should be a CNAME to the mail host (autodiscover, webmail). The server's own
    addresses work too, with a note: then a move has one more record to change."""
    good_hosts = {_host(spec.mail_host)}
    if rec.kind == "autodiscover":
        good_hosts.add(_host(spec.webmail_host))
    ips = {ip for ip in (spec.ipv4, spec.ipv6) if ip}
    for v in ans.values:
        if _is_ip(v):
            if any(_same_ip(v, ip) for ip in ips):
                return _Eval(
                    True,
                    [
                        Diagnosis(
                            "info",
                            "alias-address",
                            f"{rec.name} works. A CNAME to {_host(spec.mail_host)} instead of "
                            f"an address would keep the server's address in one place.",
                        )
                    ],
                )
        elif _host(v) in good_hosts:
            return _Eval(True)
    shown = ", ".join(_clip(v, 60) for v in ans.values[:2])
    return _Eval(
        False,
        [
            Diagnosis(
                "error",
                "autodiscover-wrong",
                f"{rec.name} leads to {shown}, not to this server. Make it a CNAME to "
                f"{_host(spec.mail_host)} (and delete any other record at that name).",
            )
        ],
    )


def _eval_caa(ans: Answer) -> _Eval:
    issuers: list[str] = []
    for v in ans.values:
        bits = v.split(None, 2)
        if len(bits) == 3 and bits[1].lower() == "issue":
            issuers.append(bits[2].strip().strip('"').split(";")[0].strip().lower())
    if not ans.values or "letsencrypt.org" in issuers:
        return _Eval(True)
    return _Eval(
        False,
        [
            Diagnosis(
                "warning",
                "caa-blocks",
                "The domain has CAA records but none allows Let's Encrypt, so the free "
                'certificate cannot be issued. Add: 0 issue "letsencrypt.org".',
            )
        ],
    )


def _a_mx_args(term: str, default: str) -> tuple[str, int, int]:
    """Split ``a``, ``a:host``, ``a/24``, ``mx:host/24//64`` into host and prefix lengths."""
    rest = term.split(":", 1)[1] if ":" in term else term[len(re.split(r"[:/]", term)[0]) :]
    host_part, _, cidr = rest.partition("/")
    v4, v6 = 32, 128
    if cidr:
        a, _, b = cidr.partition("//")
        if a.isdigit() and int(a) <= 32:
            v4 = int(a)
        if b.isdigit() and int(b) <= 128:
            v6 = int(b)
    return (host_part or default), v4, v6


def _dkim_tags(text: str) -> dict[str, str]:
    tags: dict[str, str] = {}
    for part in text.split(";"):
        key, sep, value = part.partition("=")
        if sep:
            tags.setdefault(key.strip().lower(), value.strip())
    return tags


def _same_key(found_b64: str, expected_b64: str) -> bool:
    if found_b64 == expected_b64:
        return True
    try:
        return base64.b64decode(found_b64, validate=True) == base64.b64decode(
            expected_b64, validate=True
        )
    except (binascii.Error, ValueError):
        return False


def _sign_then_verify(spec: DomainSpec, published: str) -> tuple[bool, str]:
    """Sign a probe mail with our private key; verify it against the text as published."""
    assert spec.dkim_private_key_pem is not None
    message = (
        f"From: probe@{spec.name}\r\nTo: check@example.org\r\nSubject: DNS check\r\n"
        f"Date: {format_datetime(datetime.now(UTC))}\r\nMessage-ID: <dnscheck@{spec.name}>\r\n"
        f"\r\nA probe, never sent.\r\n"
    ).encode()
    try:
        signature = dkim.sign(
            message,
            spec.selector.encode(),
            spec.name.encode(),
            spec.dkim_private_key_pem,
            include_headers=[b"from", b"to", b"subject", b"date"],
        )
        good = dkim.verify(
            signature + message,
            dnsfunc=lambda _name, timeout=5: published.encode(),  # noqa: ARG005
        )
    except Exception as exc:
        return False, str(exc)[:100]
    return bool(good), "" if good else "signature rejected"
