"""DMARC aggregate (``rua``) reports: what receivers say about our domain.

``_dmarc.<domain> TXT "v=DMARC1; p=none; rua=mailto:dmarc-reports@<domain>"`` asks every receiver
that implements DMARC (Google, Microsoft, Yahoo, Mimecast, ...) to mail one XML report a day
([RFC 7489] section 7.2, schema in Appendix C): for every IP address that sent mail claiming to be
from the domain, how many messages, whether SPF and DKIM passed *and were aligned* with the header
``From``, and what the receiver did with them. That is the only way to learn who is using the
domain's name -- a forgotten server, a forwarder that breaks SPF, a spoofer -- before tightening
the policy from ``p=none``.

This module is the whole of it:

* :func:`report_payloads` -- the XML documents inside a received message, whatever wrapped them
  (raw XML, gzip, zip, gzip inside zip, a nested message), with hard bounds on size and count;
* :func:`parse_report` -- one report, tolerant of the variants the big receivers really send
  (namespaces, ``identifiers`` vs the older ``identities``, missing counts, epoch seconds or
  milliseconds, upper-case results, several DKIM / SPF results, a wrong encoding declaration);
* :func:`collect` -- every report in the system mailbox (a normal mailbox nobody can log in to,
  ``pyexchange-admin add-user --no-login``), de-duplicated by (reporter, report id);
* :func:`summarize` / :func:`render_text` / :func:`to_json` -- per reporting organisation and per
  source IP: count, SPF / DKIM results and alignment, disposition, and the sources that FAIL
  DMARC (neither SPF nor DKIM aligned) while using our domain.

Reports never contain message content: they hold counts, addresses of senders and domain names.
The XML is parsed with ``defusedxml`` (no entity expansion, no external references), a part is never
unpacked past :data:`MAX_XML_BYTES`, a document nested deeper than :data:`MAX_XML_DEPTH` is refused
before any tree is built, and nothing here writes to the database.
"""

from __future__ import annotations

import io
import logging
import zipfile
import zlib
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from xml.etree.ElementTree import Element, ParseError
from xml.parsers import expat

from defusedxml import ElementTree as safe_et  # noqa: N813
from defusedxml.common import DefusedXmlException
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from .content.headerguard import DEFAULT_POLICY, parse_bytes
from .store import Folder, Item, SpecialFolder, User, session_scope, user_by_address

log = logging.getLogger(__name__)

#: Largest attachment (compressed) looked at, and largest XML document it may expand to. Real
#: reports are a few KB to a few MB; anything bigger is a bomb or not a report.
MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024
MAX_XML_BYTES = 16 * 1024 * 1024
MAX_ZIP_MEMBERS = 20
MAX_NESTING = 3
#: Deepest element nesting a report may have (RFC 7489 appendix C goes six deep, so this is ample).
MAX_XML_DEPTH = 32
#: Most elements a report's document may hold. The tree built from it takes some 20 times the size
#: of the text, flat and shallow or not (a record is about 25 elements, so this is 10,000 records,
#: far above what a domain of this size is sent), so it is refused before the tree is built.
MAX_XML_ELEMENTS = 250_000
#: Most bytes of XML one message may expand to, all its attachments and layers together: the
#: per-document bound above, times a few, so that nested archives cannot multiply the work.
MAX_MESSAGE_XML_BYTES = 3 * MAX_XML_BYTES
#: A report is kept at most this many records long (a source IP per record).
MAX_RECORDS = 200_000
#: A record claims at most this many messages: above 2**53 the float conversion is not exact.
MAX_COUNT = 2**53
#: Reports arrive up to a couple of days after the period they describe.
RECEIVE_SLACK = timedelta(days=3)

#: Folders whose mail is not "received reports".
_EXCLUDED_ROLES = (
    SpecialFolder.SENT.value,
    SpecialFolder.DRAFTS.value,
    SpecialFolder.DELETED.value,
    SpecialFolder.OUTBOX.value,
)
PASS = "pass"
FAIL = "fail"


class ReportError(ValueError):
    """A document that is not a usable DMARC aggregate report."""


# --------------------------------------------------------------------------- #
# The data
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class AuthResult:
    """One ``<dkim>`` or ``<spf>`` entry of ``<auth_results>`` (what the receiver measured)."""

    domain: str
    result: str
    #: the DKIM selector, or the SPF scope (``mfrom`` / ``helo``)
    detail: str = ""


@dataclass(frozen=True, slots=True)
class Policy:
    """``<policy_published>``: the DMARC record the receiver saw."""

    domain: str
    p: str = ""
    sp: str = ""
    pct: str = ""
    adkim: str = ""
    aspf: str = ""


@dataclass(frozen=True, slots=True)
class Record:
    """One ``<record>``: ``count`` messages from ``source_ip`` with the same verdicts."""

    source_ip: str
    count: int
    disposition: str
    #: ``policy_evaluated``: did DKIM / SPF pass AND align with the header From
    dkim: str
    spf: str
    header_from: str
    envelope_from: str = ""
    reasons: tuple[str, ...] = ()
    dkim_results: tuple[AuthResult, ...] = ()
    spf_results: tuple[AuthResult, ...] = ()

    @property
    def dmarc_pass(self) -> bool:
        """DMARC passes when SPF or DKIM passed aligned ([RFC 7489] section 3.1)."""
        return self.dkim == PASS or self.spf == PASS


@dataclass(frozen=True, slots=True)
class Report:
    org: str
    email: str
    report_id: str
    begin: datetime
    end: datetime
    policy: Policy
    records: tuple[Record, ...]
    filename: str = ""

    @property
    def identity(self) -> tuple[str, str]:
        """What makes two copies of a report the same report."""
        return (self.org.lower(), self.report_id)

    @property
    def messages(self) -> int:
        return sum(r.count for r in self.records)


# --------------------------------------------------------------------------- #
# Finding the XML inside a message
# --------------------------------------------------------------------------- #


def _looks_like_xml(data: bytes) -> bool:
    return data.lstrip(b"\xef\xbb\xbf \t\r\n")[:1] == b"<"


def _gunzip(data: bytes) -> bytes | None:
    """``data`` gunzipped, or ``None`` if it is not gzip or expands past :data:`MAX_XML_BYTES`."""
    try:
        inflater = zlib.decompressobj(wbits=31)  # gzip framing
        out = inflater.decompress(data, MAX_XML_BYTES + 1)
        if len(out) > MAX_XML_BYTES or inflater.unconsumed_tail:
            return None
        return out
    except (zlib.error, EOFError, OSError):
        return None


def _unzip(data: bytes) -> Iterator[tuple[str, bytes]]:
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except (zipfile.BadZipFile, OSError):
        return
    with archive:
        members = [i for i in archive.infolist() if not i.is_dir()][:MAX_ZIP_MEMBERS]
        total = 0
        for info in members:
            total += info.file_size
            if info.file_size > MAX_XML_BYTES or total > MAX_XML_BYTES:
                log.warning("DMARC report archive member %r is too large; skipped", info.filename)
                continue
            try:
                with archive.open(info) as member:
                    body = member.read(MAX_XML_BYTES + 1)
            except (zipfile.BadZipFile, RuntimeError, OSError, EOFError, NotImplementedError):
                continue
            if len(body) <= MAX_XML_BYTES:
                yield info.filename, body


def unpack(name: str, data: bytes, *, depth: int = 0) -> Iterator[tuple[str, bytes]]:
    """The XML documents in ``data``: itself if it is XML, or what a zip / gzip layer holds
    (layers may nest, to :data:`MAX_NESTING`). Anything else yields nothing."""
    if depth > MAX_NESTING or not data:
        return
    if data[:4] == b"PK\x03\x04":
        for inner_name, inner in _unzip(data):
            yield from unpack(inner_name, inner, depth=depth + 1)
    elif data[:2] == b"\x1f\x8b":
        inner = _gunzip(data)
        if inner is not None:
            yield from unpack(name.removesuffix(".gz"), inner, depth=depth + 1)
    elif _looks_like_xml(data):
        yield name, data


def report_payloads(raw_mime: bytes) -> Iterator[tuple[str, bytes]]:
    """Every XML document attached to (or forming) the message ``raw_mime``.

    A part is considered whatever its declared type or name -- receivers label reports
    ``application/zip``, ``application/gzip``, ``application/x-gzip``, ``application/octet-stream``,
    ``text/xml`` or nothing sensible, and Mimecast has been seen double-gzipping -- by looking at
    what the bytes are. Plain text and HTML parts (the human-readable note) are skipped; a message
    forwarded as an attachment (``message/rfc822``) is walked like the message itself."""
    try:
        # (the bounded parser every ingress uses, with the reader that is total over a parameter:
        # compat32's ``get_filename`` raises a bare ValueError for a file name whose RFC 2231
        # charset has a NUL in it, and anyone may mail this mailbox)
        message = parse_bytes(raw_mime, DEFAULT_POLICY)
    except Exception:  # noqa: BLE001 - an unreadable message holds no report
        return
    total = 0
    for part in message.walk():
        is_note = part.get_content_maintype() == "text" and part.get_content_subtype() in (
            "plain",
            "html",
        )
        if part.is_multipart() or is_note:
            continue
        try:
            payload = part.get_payload(decode=True)
        except Exception:  # noqa: BLE001 - a part that cannot be decoded is skipped
            continue
        if not isinstance(payload, bytes) or not payload:
            continue
        if len(payload) > MAX_ATTACHMENT_BYTES:
            log.warning("DMARC report attachment of %d bytes is too large; skipped", len(payload))
            continue
        for name, document in unpack(part.get_filename() or "", payload):
            total += len(document)
            if total > MAX_MESSAGE_XML_BYTES:
                log.warning(
                    "DMARC report message expands past %d bytes; the rest is skipped", total
                )
                return
            yield name, document


# --------------------------------------------------------------------------- #
# Parsing one report
# --------------------------------------------------------------------------- #


def _name(element: Element) -> str:
    tag = element.tag
    return tag.rsplit("}", 1)[-1].lower() if isinstance(tag, str) else ""


def _child(element: Element | None, *names: str) -> Element | None:
    """The first child of ``element`` whose (namespace-less, case-folded) name is in ``names``."""
    if element is None:
        return None
    for child in element:
        if _name(child) in names:
            return child
    return None


def _children(element: Element | None, name: str) -> list[Element]:
    return [] if element is None else [c for c in element if _name(c) == name]


def _text(element: Element | None, *names: str) -> str:
    target = _child(element, *names) if names else element
    return (target.text or "").strip() if target is not None else ""


def _when(text: str) -> datetime:
    """A report time: epoch seconds (the RFC), epoch milliseconds (seen), or an ISO 8601 string."""
    text = text.strip()
    try:
        number = float(text)
    except ValueError:
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ReportError(f"unreadable report time {text!r}") from exc
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    if number > 1e11:  # milliseconds
        number /= 1000.0
    try:
        return datetime.fromtimestamp(number, UTC)
    except (OverflowError, OSError, ValueError) as exc:
        raise ReportError(f"report time out of range: {text!r}") from exc


def _count(text: str) -> int:
    try:
        count = max(0, int(float(text)))
    except ValueError:
        return 1  # a record that does not say how many stands for (at least) one message
    except OverflowError as exc:  # ("1e999" reads as infinity: no receiver counts that many)
        raise ReportError(f"record count out of range: {text[:40]!r}") from exc
    if count > MAX_COUNT:
        raise ReportError(f"record count out of range: {text[:40]!r}")
    return count


def _verdict(text: str) -> str:
    """``pass`` / ``fail`` (anything a receiver reports other than a pass is a fail)."""
    return PASS if text.strip().lower() == PASS else FAIL


def _results(parent: Element | None, kind: str, detail: str) -> tuple[AuthResult, ...]:
    return tuple(
        AuthResult(
            domain=_text(e, "domain").lower(),
            result=_text(e, "result").lower(),
            detail=_text(e, detail),
        )
        for e in _children(parent, kind)
    )


def _record(element: Element) -> Record | None:
    row = _child(element, "row")
    source_ip = _text(row, "source_ip")
    if not source_ip:
        return None
    evaluated = _child(row, "policy_evaluated")
    identifiers = _child(element, "identifiers", "identities")
    auth = _child(element, "auth_results")
    reasons = tuple(
        " ".join(filter(None, (_text(r, "type"), _text(r, "comment"))))
        for r in _children(evaluated, "reason")
    )
    return Record(
        source_ip=source_ip,
        count=_count(_text(row, "count")),
        disposition=_text(evaluated, "disposition").lower() or "none",
        dkim=_verdict(_text(evaluated, "dkim")),
        spf=_verdict(_text(evaluated, "spf")),
        header_from=_text(identifiers, "header_from").lower(),
        envelope_from=_text(identifiers, "envelope_from").lower(),
        reasons=tuple(r for r in reasons if r),
        dkim_results=_results(auth, "dkim", "selector"),
        spf_results=_results(auth, "spf", "scope"),
    )


def _check_depth(data: bytes) -> None:
    """:class:`ReportError` if ``data`` nests elements deeper than :data:`MAX_XML_DEPTH`, or holds
    more than :data:`MAX_XML_ELEMENTS` of them.

    One pass of a bare expat parser that only counts start and end tags: it builds no tree and
    stops at the limit, where the real parse would build one some 40 times the size of the text
    (a flat document of tiny elements is the worst: 25 MB of ``<a/>`` is 600 MB of tree).
    Being a tokenizer it is not fooled by tags inside comments or CDATA. It expands no entity (a
    declaration ends the scan) and fetches nothing."""
    depth = elements = 0

    def start(name: str, attributes: dict[str, str]) -> None:
        nonlocal depth, elements
        depth += 1
        elements += 1
        if depth > MAX_XML_DEPTH or elements > MAX_XML_ELEMENTS:
            raise expat.ExpatError("too deep or too many")  # (ends the scan)

    def end(name: str) -> None:
        nonlocal depth
        depth -= 1

    def entity(*declaration: object) -> None:
        raise expat.ExpatError("entity declaration")  # (ends the scan; the real parse refuses it)

    parser = expat.ParserCreate()
    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.EntityDeclHandler = entity
    # What cannot be read here (bad bytes, an unknown encoding) is the real parse's to refuse.
    with suppress(expat.ExpatError, ValueError, LookupError):
        parser.Parse(data, True)
    if depth > MAX_XML_DEPTH:
        raise ReportError(f"elements nested more than {MAX_XML_DEPTH} levels deep")
    if elements > MAX_XML_ELEMENTS:
        raise ReportError(f"more than {MAX_XML_ELEMENTS} elements")


def _root(data: bytes) -> Element:
    """The document element, parsed without entity expansion; a wrong encoding declaration is
    survived by re-reading the text as UTF-8 (else Latin-1) with the declaration dropped. A
    document nested deeper than :data:`MAX_XML_DEPTH` is refused before any tree is built."""
    _check_depth(data)
    try:
        return safe_et.fromstring(data)
    except DefusedXmlException as exc:
        raise ReportError(f"refused XML construct ({type(exc).__name__})") from exc
    except (ParseError, ValueError, LookupError) as first:  # (LookupError: an unknown encoding)
        text = data.decode("utf-8", errors="replace") if _is_utf8(data) else data.decode("latin-1")
        text = text.lstrip("\ufeff \t\r\n")
        if text.startswith("<?xml") and "?>" in text:
            text = text[text.find("?>") + 2 :]
        reread = text.encode("utf-8")
        _check_depth(reread)  # (the scan above may have stopped at the bad byte)
        try:
            return safe_et.fromstring(reread)
        except DefusedXmlException as exc:
            raise ReportError(f"refused XML construct ({type(exc).__name__})") from exc
        except (ParseError, ValueError, LookupError):
            raise ReportError(f"not well-formed XML ({first})") from first


def _is_utf8(data: bytes) -> bool:
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def parse_report(data: bytes, filename: str = "") -> Report:
    """The :class:`Report` in the XML document ``data``; :class:`ReportError` if it is not one."""
    root = _root(data)
    if _name(root) != "feedback":
        raise ReportError("not a DMARC aggregate report (no <feedback> element)")
    meta = _child(root, "report_metadata")
    published = _child(root, "policy_published")
    if meta is None or published is None:
        raise ReportError("missing report_metadata or policy_published")
    span = _child(meta, "date_range")
    begin, end = _when(_text(span, "begin")), _when(_text(span, "end"))
    records: list[Record] = []
    for element in _children(root, "record"):
        record = _record(element)
        if record is not None:
            records.append(record)
        if len(records) >= MAX_RECORDS:
            break
    domain = _text(published, "domain").lower()
    if not domain:
        raise ReportError("policy_published has no domain")
    return Report(
        org=_text(meta, "org_name") or "(unknown reporter)",
        email=_text(meta, "email"),
        report_id=_text(meta, "report_id"),
        begin=begin,
        end=end,
        policy=Policy(
            domain=domain,
            p=_text(published, "p").lower(),
            sp=_text(published, "sp").lower(),
            pct=_text(published, "pct"),
            adkim=_text(published, "adkim").lower(),
            aspf=_text(published, "aspf").lower(),
        ),
        records=tuple(records),
        filename=filename,
    )


# --------------------------------------------------------------------------- #
# The mailbox
# --------------------------------------------------------------------------- #


@dataclass(slots=True)
class Collected:
    reports: list[Report] = field(default_factory=list)
    #: messages looked at, attachments that were not usable reports, repeated reports dropped
    messages: int = 0
    unusable: int = 0
    duplicates: int = 0


def find_report_mailbox(factory: sessionmaker[Session], address: str | None) -> str | None:
    """The report mailbox: ``address`` if it is a local user, else the one local user whose
    address starts ``dmarc-reports@``; ``None`` if there is no such user."""
    with session_scope(factory) as db:
        if address:
            user = user_by_address(db, address.strip())
            return user.primary_address if user is not None else None
        found = db.scalars(
            select(User.primary_address).where(User.primary_address.like("dmarc-reports@%"))
        ).all()
        return found[0] if len(found) == 1 else None


def collect(
    factory: sessionmaker[Session], address: str, *, since: datetime, batch: int = 25
) -> Collected:
    """Every report in ``address``'s mailbox received at or after ``since`` (read only).

    All received-mail folders are read -- a report from a receiver whose own DMARC check failed
    lands in Junk -- but not Sent / Drafts / Deleted Items. Copies of one report (re-sent, or
    forwarded by the owner) count once."""
    out = Collected()
    seen: set[tuple[str, str]] = set()
    with session_scope(factory) as db:
        user = user_by_address(db, address)
        if user is None or user.mailbox is None:
            raise LookupError(f"no mailbox for {address}")
        folder_ids = [
            f.id
            for f in db.scalars(select(Folder).where(Folder.mailbox_id == user.mailbox.id))
            if f.special_role not in _EXCLUDED_ROLES
            and f.special_role not in (SpecialFolder.ROOT.value, SpecialFolder.MAILBOX_ROOT.value)
        ]
        item_ids = list(
            db.scalars(
                select(Item.id)
                .where(Item.folder_id.in_(folder_ids), Item.is_associated.is_(False))
                .where(Item.created_at >= since.astimezone(UTC))
                .order_by(Item.id)
            )
        )
    for start in range(0, len(item_ids), batch):
        with session_scope(factory) as db:
            # (read from the store a row at a time and put on no instance: a batch holds its
            # messages as the list of bytes and nothing else of them)
            raws = [
                raw
                for item_id in item_ids[start : start + batch]
                if (raw := Item.mime_blob.read_row(db, item_id))
            ]
        for raw in raws:
            out.messages += 1
            for name, xml in report_payloads(raw):
                try:
                    report = parse_report(xml, name)
                except ReportError as exc:
                    out.unusable += 1
                    log.info("DMARC report attachment %r not usable: %s", name, exc)
                    continue
                if report.identity in seen and report.report_id:
                    out.duplicates += 1
                    continue
                seen.add(report.identity)
                out.reports.append(report)
    return out


# --------------------------------------------------------------------------- #
# Summaries
# --------------------------------------------------------------------------- #


@dataclass(slots=True)
class Source:
    """All messages one reporter saw from one IP address (within the period)."""

    ip: str
    count: int = 0
    spf_aligned: int = 0
    dkim_aligned: int = 0
    dmarc_pass: int = 0
    dispositions: Counter[str] = field(default_factory=Counter)
    header_from: set[str] = field(default_factory=set)
    envelope_from: set[str] = field(default_factory=set)
    spf_domains: set[str] = field(default_factory=set)
    dkim_domains: set[str] = field(default_factory=set)
    reasons: set[str] = field(default_factory=set)
    #: the domains (of the reports' published policy) this source's messages were about
    domains: set[str] = field(default_factory=set)
    rdns: str | None = None

    @property
    def failed(self) -> int:
        return self.count - self.dmarc_pass


@dataclass(slots=True)
class DomainTotals:
    """Everything the reports said about ONE domain (the policy domain of the report)."""

    domain: str
    reports: int = 0
    messages: int = 0
    dmarc_pass: int = 0
    spf_aligned: int = 0
    dkim_aligned: int = 0
    #: the policy as published in the newest report for this domain
    policy: Policy | None = None

    @property
    def failed(self) -> int:
        return self.messages - self.dmarc_pass


@dataclass(slots=True)
class Reporter:
    org: str
    reports: int = 0
    messages: int = 0
    sources: dict[str, Source] = field(default_factory=dict)


@dataclass(slots=True)
class Summary:
    domains: list[str]
    days: int
    start: datetime
    end: datetime
    reports: int
    messages: int
    reporters: list[Reporter]
    policy: Policy | None
    #: the policy as published in the newest report
    skipped: int = 0
    #: the same totals per domain, by domain name (one entry when only one domain reports)
    by_domain: dict[str, DomainTotals] = field(default_factory=dict)

    def failing_sources(self) -> list[tuple[str, Source]]:
        """``(reporting org, source)`` for every source with a message that failed DMARC, most
        failed messages first."""
        found = [(r.org, s) for r in self.reporters for s in r.sources.values() if s.failed > 0]
        return sorted(found, key=lambda item: (-item[1].failed, item[1].ip, item[0]))

    @property
    def failed_messages(self) -> int:
        return sum(s.failed for r in self.reporters for s in r.sources.values())

    @property
    def aligned(self) -> tuple[int, int, int]:
        """``(DMARC-pass, SPF-aligned, DKIM-aligned)`` message counts over everything."""
        sources = [s for r in self.reporters for s in r.sources.values()]
        return (
            sum(s.dmarc_pass for s in sources),
            sum(s.spf_aligned for s in sources),
            sum(s.dkim_aligned for s in sources),
        )


def summarize(
    reports: Iterable[Report], *, days: int, now: datetime | None = None, skipped: int = 0
) -> Summary:
    """Group ``reports`` (those covering the last ``days`` days) by reporting organisation and
    source IP."""
    now = now or datetime.now(UTC)
    start = now - timedelta(days=days)
    chosen = sorted((r for r in reports if r.end >= start), key=lambda r: r.end)
    by_org: dict[str, Reporter] = {}
    by_domain: dict[str, DomainTotals] = {}
    for report in chosen:
        reporter = by_org.setdefault(report.org.lower(), Reporter(report.org))
        reporter.reports += 1
        totals = by_domain.setdefault(report.policy.domain, DomainTotals(report.policy.domain))
        totals.reports += 1
        totals.policy = report.policy  # `chosen` is oldest first: the last one stays
        for record in report.records:
            totals.messages += record.count
            totals.spf_aligned += record.count if record.spf == PASS else 0
            totals.dkim_aligned += record.count if record.dkim == PASS else 0
            totals.dmarc_pass += record.count if record.dmarc_pass else 0
            source = reporter.sources.setdefault(record.source_ip, Source(record.source_ip))
            reporter.messages += record.count
            source.count += record.count
            source.spf_aligned += record.count if record.spf == PASS else 0
            source.dkim_aligned += record.count if record.dkim == PASS else 0
            source.dmarc_pass += record.count if record.dmarc_pass else 0
            source.dispositions[record.disposition] += record.count
            if record.header_from:
                source.header_from.add(record.header_from)
            if record.envelope_from:
                source.envelope_from.add(record.envelope_from)
            source.spf_domains.update(a.domain for a in record.spf_results if a.domain)
            source.dkim_domains.update(a.domain for a in record.dkim_results if a.domain)
            source.reasons.update(record.reasons)
            source.domains.add(report.policy.domain)
    reporters = sorted(by_org.values(), key=lambda r: (-r.messages, r.org.lower()))
    domains = sorted({r.policy.domain for r in chosen})
    return Summary(
        domains=domains,
        days=days,
        start=start,
        end=now,
        reports=len(chosen),
        messages=sum(r.messages for r in reporters),
        reporters=reporters,
        policy=chosen[-1].policy if chosen else None,
        skipped=skipped,
        by_domain=dict(sorted(by_domain.items())),
    )


def resolve_names(
    summary: Summary,
    lookup: Callable[[str], str | None],
    *,
    limit: int = 40,
    workers: int = 8,
) -> None:
    """Fill ``Source.rdns`` through ``lookup`` for the sources worth knowing (every failing one,
    then the biggest), at most ``limit`` distinct addresses, in parallel."""
    failing = [s for _, s in summary.failing_sources()]
    biggest = sorted(
        (s for r in summary.reporters for s in r.sources.values()), key=lambda s: -s.count
    )
    wanted: dict[str, None] = {}
    for source in [*failing, *biggest]:
        if len(wanted) < limit:
            wanted.setdefault(source.ip, None)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        names = dict(zip(wanted, pool.map(lookup, wanted), strict=True))
    for reporter in summary.reporters:
        for source in reporter.sources.values():
            source.rdns = names.get(source.ip)


def reverse_name(ip: str, *, lifetime: float = 2.0) -> str | None:
    """The first PTR name of ``ip`` (not forward-confirmed: for display), or ``None``."""
    import dns.exception
    import dns.resolver
    import dns.reversename

    try:
        resolver = dns.resolver.Resolver()
        resolver.lifetime = lifetime
        answer = resolver.resolve(dns.reversename.from_address(ip), "PTR")
        return str(next(iter(answer)).target).rstrip(".").lower()
    except (dns.exception.DNSException, ValueError, StopIteration):
        return None


# --------------------------------------------------------------------------- #
# Output
# --------------------------------------------------------------------------- #


def _day(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%d")


def _percent(part: int, whole: int) -> str:
    return f"{100.0 * part / whole:.1f}%" if whole else "n/a"


def render_text(summary: Summary, *, mailbox: str = "") -> str:
    """The human-readable report."""
    domains = ", ".join(summary.domains) or "(no reports)"
    lines = [
        f"DMARC aggregate reports for {domains}: {_day(summary.start)} .. {_day(summary.end)} "
        f"({summary.days} days)" + (f", mailbox {mailbox}" if mailbox else ""),
        f"{summary.reports} reports from {len(summary.reporters)} organisations, "
        f"{summary.messages} messages",
    ]
    if summary.policy is not None and len(summary.by_domain) < 2:
        pol = summary.policy
        lines.append(
            f"policy seen by receivers: p={pol.p or '?'} sp={pol.sp or '-'} pct={pol.pct or '100'} "
            f"adkim={pol.adkim or 'r'} aspf={pol.aspf or 'r'}"
        )
    if not summary.reports:
        lines.append(
            "No reports in this period. Reports come from receivers that implement DMARC, about a "
            "day after they receive mail from the domain; check that the _dmarc record's rua= "
            "points at this mailbox."
        )
    passed, spf, dkim = summary.aligned
    if summary.messages:
        lines.append(
            f"DMARC pass {_percent(passed, summary.messages)}  (SPF aligned "
            f"{_percent(spf, summary.messages)}, DKIM aligned {_percent(dkim, summary.messages)})"
        )
    if len(summary.by_domain) > 1:
        lines.append("per domain:")
        for totals in summary.by_domain.values():
            pol = totals.policy
            lines.append(
                f"  {totals.domain}: {totals.messages} msg in {totals.reports} report(s), DMARC "
                f"pass {_percent(totals.dmarc_pass, totals.messages)} (SPF aligned "
                f"{_percent(totals.spf_aligned, totals.messages)}, DKIM aligned "
                f"{_percent(totals.dkim_aligned, totals.messages)}), "
                f"{totals.failed} failing, policy p={(pol.p if pol else '') or '?'}"
            )
    for reporter in summary.reporters:
        lines += [
            "",
            f"== {reporter.org}: {reporter.reports} report(s), {reporter.messages} message(s)",
        ]
        for source in sorted(reporter.sources.values(), key=lambda s: (-s.count, s.ip)):
            who = f"{source.ip}" + (f" ({source.rdns})" if source.rdns else "")
            disposition = ",".join(f"{k}:{v}" for k, v in sorted(source.dispositions.items()))
            flag = ""
            if source.failed:
                flag = (
                    f"  *** {source.failed} FAIL DMARC (neither SPF nor DKIM aligned) while "
                    f"using {'/'.join(sorted(source.header_from)) or 'the domain'}"
                )
            lines.append(
                f"  {who}: {source.count} msg  spf-aligned {source.spf_aligned}  "
                f"dkim-aligned {source.dkim_aligned}  disposition {disposition}{flag}"
            )
            detail = []
            if source.envelope_from:
                detail.append("envelope-from " + ", ".join(sorted(source.envelope_from)))
            if source.dkim_domains:
                detail.append("dkim d=" + ", ".join(sorted(source.dkim_domains)))
            if source.reasons:
                detail.append("override: " + "; ".join(sorted(source.reasons)))
            if detail and source.failed:
                lines.append("      " + " | ".join(detail))
    failing = summary.failing_sources()
    lines.append("")
    if failing:
        lines.append(
            f"ATTENTION: {summary.failed_messages} message(s) "
            f"({_percent(summary.failed_messages, summary.messages)}) from "
            f"{len({s.ip for _, s in failing})} source(s) failed DMARC while using the domain:"
        )
        for org, source in failing[:20]:
            lines.append(
                f"  {source.ip}"
                + (f" ({source.rdns})" if source.rdns else "")
                + f"  {source.failed} msg, seen by {org}"
            )
    elif summary.messages:
        lines.append("Every reported message passed DMARC.")
    if summary.skipped:
        lines.append(f"({summary.skipped} attachment(s) could not be read as reports.)")
    return "\n".join(lines)


def to_json(summary: Summary, *, mailbox: str = "") -> dict[str, Any]:
    """The summary as plain data (what the weekly digest reads)."""
    passed, spf, dkim = summary.aligned
    policy = summary.policy
    return {
        "mailbox": mailbox,
        "domains": summary.domains,
        "days": summary.days,
        "from": _day(summary.start),
        "to": _day(summary.end),
        "reports": summary.reports,
        "messages": summary.messages,
        "dmarc_pass": passed,
        "spf_aligned": spf,
        "dkim_aligned": dkim,
        "skipped": summary.skipped,
        "policy": None
        if policy is None
        else {
            "p": policy.p,
            "sp": policy.sp,
            "pct": policy.pct,
            "adkim": policy.adkim,
            "aspf": policy.aspf,
        },
        "by_domain": {
            totals.domain: {
                "reports": totals.reports,
                "messages": totals.messages,
                "dmarc_pass": totals.dmarc_pass,
                "spf_aligned": totals.spf_aligned,
                "dkim_aligned": totals.dkim_aligned,
                "failing_messages": totals.failed,
                "policy": None
                if totals.policy is None
                else {
                    "p": totals.policy.p,
                    "sp": totals.policy.sp,
                    "pct": totals.policy.pct,
                    "adkim": totals.policy.adkim,
                    "aspf": totals.policy.aspf,
                },
            }
            for totals in summary.by_domain.values()
        },
        "reporters": [
            {"org": r.org, "reports": r.reports, "messages": r.messages} for r in summary.reporters
        ],
        "failing": {
            "messages": summary.failed_messages,
            "sources": [
                {
                    "ip": s.ip,
                    "rdns": s.rdns,
                    "org": org,
                    "messages": s.failed,
                    "domains": sorted(s.domains),
                    "header_from": sorted(s.header_from),
                    "envelope_from": sorted(s.envelope_from),
                    "dkim_domains": sorted(s.dkim_domains),
                }
                for org, s in summary.failing_sources()
            ],
        },
    }
