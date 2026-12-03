"""Find personal and deployment-specific information in the repository's files.

Two kinds of check:

* **Generic checks** need no secret, so they can guard the public tree: every e-mail address,
  URL host and host name must be under a reserved name (``example.org``, ``*.test``, ...) or on
  an allowlist of public names the code legitimately mentions; every IP address must be private,
  loopback or a documentation range; no absolute home paths; no private-key blocks or
  well-known token formats.
* **Term checks** read a private list (``--terms FILE``, lines of ``category<TAB>term``) kept
  outside the repository: real accounts, names, domains, hosts, ids. It is never committed.

Text is read as UTF-8 (falling back to Latin-1); in Python files only string literals and
comments are scanned for bare host names (identifiers like ``request.app`` are not hosts). Runs
of base64 are decoded and their text scanned too; SQLite files are read value by value. A dotted
quad of small numbers (``3.1.4.1``) is reported as a likely spec section, not as an address.
The report is JSON plus a Markdown summary.

    uv run python scripts/pii_scan.py --terms ~/private/terms.tsv --out /tmp/report
"""

from __future__ import annotations

import argparse
import base64
import binascii
import io
import ipaddress
import json
import quopri
import re
import sqlite3
import subprocess
import sys
import tokenize
import urllib.parse
import zlib
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import asdict, dataclass
from pathlib import Path

#: Names reserved for documentation and testing (RFC 2606, RFC 6761) and local-only names.
RESERVED_SUFFIXES = (
    ".example",
    ".test",
    ".invalid",
    ".localhost",
    ".local",
    ".localdomain",
    ".internal",
    ".home.arpa",
)
RESERVED_DOMAINS = frozenset({"example.org", "example.com", "example.net", "localhost"})

#: Top-level labels that count as a host name when seen bare (``mail.foo.me``). Everything with an
#: ``@`` or after ``://`` is checked whatever its TLD.
_BARE_TLDS = (
    "com|net|org|me|ai|io|uk|ac|de|fr|nl|eu|co|info|biz|dev|app|cloud|us|ca|au|cn|jp|ch|se|no|fi|it|es"
    "|be|at|pl|ru|in|xyz|tech|online|site|email|mail|edu|gov|ly|sh|so|to|tv|cc|ws|nz|ie|dk|cz|pt|br"
)
_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
EMAIL = re.compile(
    rf"(?<![A-Za-z0-9._%+=-])[A-Za-z0-9._%+=-]{{1,64}}@((?:{_LABEL}\.)+[A-Za-z]{{2,24}})\b"
)
URL_HOST = re.compile(
    rf"[A-Za-z][A-Za-z0-9+.-]*://(?:[^/@\s\"'<>]*@)?((?:{_LABEL}\.)+[A-Za-z]{{2,24}})\b"
)
BARE_HOST = re.compile(
    rf"(?<![A-Za-z0-9._@/-])((?:{_LABEL}\.)+(?:{_BARE_TLDS}))(?![A-Za-z0-9-]|\.[A-Za-z0-9])", re.I
)
_OCTET = r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)"
IPV4 = re.compile(rf"(?<![0-9.])({_OCTET}(?:\.{_OCTET}){{3}})(?![0-9]|\.\d|\.in-addr\.arpa)")
#: Spec section numbers look like addresses: ``3.1.4.1``, ``2.2.3.110`` (first part 1-9).
SECTION_LIKE = re.compile(r"[1-9]\.\d{1,2}\.\d{1,2}\.\d{1,3}")
_HEX = r"[0-9A-Fa-f]"
IPV6 = re.compile(
    rf"(?<!{_HEX[:-1]}:])((?:{_HEX}{{1,4}}:){{2,7}}{_HEX}{{0,4}}(?::{_HEX}{{1,4}})*)(?!{_HEX[:-1]}:])"
)
HOME_PATH = re.compile(
    r"(?:/root/|/home/[A-Za-z0-9_.-]+/|/Users/[A-Za-z0-9_.-]+/|C:\\\\?Users\\\\?[A-Za-z0-9_.-]+)"
)
SECRET = re.compile(
    r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |ENCRYPTED )?PRIVATE KEY-----"
    r"|\bAKIA[0-9A-Z]{16}\b|\bgh[pousr]_[A-Za-z0-9]{36,}\b|\bgithub_pat_[A-Za-z0-9_]{40,}\b"
    r"|\bxox[abpr]-[A-Za-z0-9-]{10,}\b|\bsk-[A-Za-z0-9]{32,}\b"
)
B64_RUN = re.compile(r"[A-Za-z0-9+/]{24,}={0,2}")

#: Documentation ranges (RFC 5737, RFC 3849) are what examples should use.
DOC_NETS = [
    ipaddress.ip_network(n)
    for n in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24", "2001:db8::/32")
]

SKIP_DIRS = {
    ".git",
    ".venv",
    "__pycache__",
    ".ruff_cache",
    ".pytest_cache",
    ".full-suite",
    "node_modules",
}


@dataclass(frozen=True)
class Hit:
    path: str
    line: int
    check: str  # term | domain | ip | path | secret
    category: str  # the term's category, or a sub-kind of the generic check
    match: str
    via: str = ""  # "base64" / "sqlite" when found in decoded content


def is_reserved_host(host: str) -> bool:
    host = host.lower().rstrip(".")
    # a file name after the host ("user@example.org.2026-01-03.jsonl"): judge the host part
    host = re.sub(r"\.\d[\w.-]*$", "", host)
    if host in RESERVED_DOMAINS or any(host.endswith("." + d) for d in RESERVED_DOMAINS):
        return True
    return any(host.endswith(s) or host == s[1:] for s in RESERVED_SUFFIXES)


def ip_kind(text: str) -> str | None:
    """None for an address that may appear (private, loopback, documentation...), else its kind."""
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        return None
    if any(ip in net for net in DOC_NETS):
        return None
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_unspecified
        or ip.is_reserved
    ):
        return None
    if ip.version == 4 and SECTION_LIKE.fullmatch(text):
        return "section-like"
    return f"public-ipv{ip.version}"


# --------------------------------------------------------------------------- #
# Reading files
# --------------------------------------------------------------------------- #


def tracked_files(root: Path) -> list[Path]:
    try:
        out = subprocess.run(
            ["git", "ls-files", "-z"], cwd=root, check=True, capture_output=True
        ).stdout
        names = [n for n in out.decode().split("\0") if n]
    except (OSError, subprocess.CalledProcessError):
        names = [
            str(p.relative_to(root))
            for p in root.rglob("*")
            if p.is_file() and not (SKIP_DIRS & set(p.relative_to(root).parts))
        ]
    return [root / n for n in sorted(names) if (root / n).is_file()]


def decode_text(data: bytes) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("latin-1")


def sqlite_text(path: Path) -> str:
    """Every value of every table, one per line; zlib/gzip blobs unpacked, then read as text."""
    con = sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)
    out: list[str] = []
    try:
        tables = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        out.extend(r[0] or "" for r in con.execute("SELECT sql FROM sqlite_master"))
        for table in tables:
            for row in con.execute(f'SELECT * FROM "{table}"'):
                for value in row:
                    if isinstance(value, bytes):
                        for unpack in (lambda b: zlib.decompress(b, 47), lambda b: b):
                            try:
                                value = unpack(value)
                                break
                            except zlib.error:
                                continue
                        out.extend(decode_text(value).split("\n"))
                    elif value is not None:
                        out.extend(str(value).split("\n"))
    finally:
        con.close()
    return "\n".join(out)


def python_spans(text: str) -> list[tuple[int, str]] | None:
    """(line, text) of each string literal and comment; None if the file does not tokenize."""
    spans: list[tuple[int, str]] = []
    try:
        for tok in tokenize.generate_tokens(io.StringIO(text).readline):
            if tok.type in (tokenize.STRING, tokenize.COMMENT) or tok.type == getattr(
                tokenize, "FSTRING_MIDDLE", -1
            ):
                spans.append((tok.start[0], tok.string))
    except (tokenize.TokenError, IndentationError, SyntaxError):
        return None
    return spans


def lines_of(text: str, first: int = 1) -> Iterator[tuple[int, str]]:
    for offset, line in enumerate(text.split("\n")):
        yield first + offset, line


def decoded_runs(line: str) -> Iterator[str]:
    """Printable text decoded from the base64 runs of one line (bytes as Latin-1 and UTF-16)."""
    for match in B64_RUN.finditer(line):
        run = match.group(0)
        if (
            not re.search(r"[0-9+/]", run)
            or not re.search(r"[a-z]", run)
            or not re.search(r"[A-Z]", run)
        ):
            continue  # an identifier or a word, not base64
        try:
            data = base64.b64decode(run + "=" * (-len(run) % 4), validate=False)
        except (binascii.Error, ValueError):
            continue
        for text in (data.decode("latin-1"), data.decode("utf-16-le", errors="ignore")):
            printable = sum(ch.isprintable() for ch in text)
            if text and printable / len(text) > 0.6:
                yield text


#: An RFC 2047 encoded word: ``=?charset?Q|B?text?=``.
ENCODED_WORD = re.compile(r"=\?([^?\s]+)\?([QqBb])\?([^?\s]*)\?=")
#: A quoted-printable or percent escape of one byte.
QP_ESCAPE = re.compile(r"=[0-9A-Fa-f]{2}")
PCT_ESCAPE = re.compile(r"%[0-9A-Fa-f]{2}")


def _word_text(charset: str, encoding: str, payload: str) -> str | None:
    try:
        if encoding in "Bb":
            data = base64.b64decode(payload + "=" * (-len(payload) % 4), validate=False)
        else:
            data = quopri.decodestring(payload.replace("_", " ").encode("latin-1"), header=True)
        return data.decode(charset if charset.lower() != "unknown-8bit" else "latin-1", "replace")
    except (binascii.Error, ValueError, LookupError, UnicodeError):
        return None


def decoded_texts(line: str) -> Iterator[tuple[str, str]]:
    """``(via, text)`` for each encoded form in one line a name could hide in: base64 runs,
    RFC 2047 encoded words, quoted-printable escapes and percent escapes."""
    for text in decoded_runs(line):
        yield "base64", text
    for match in ENCODED_WORD.finditer(line):
        text = _word_text(*match.groups())
        if text:
            yield "encoded-word", text
    if QP_ESCAPE.search(line):
        try:
            text = quopri.decodestring(line.encode("latin-1", "replace")).decode("utf-8", "replace")
        except (binascii.Error, ValueError):
            text = ""
        if text and text != line:
            yield "quoted-printable", text
    if PCT_ESCAPE.search(line):
        text = urllib.parse.unquote(line, errors="replace")
        if text != line:
            yield "percent", text


# --------------------------------------------------------------------------- #
# Checks
# --------------------------------------------------------------------------- #


def term_hits(
    text: str, terms: list[tuple[str, str, re.Pattern[str]]]
) -> Iterator[tuple[str, str]]:
    """(category, term) of each term in ``text``: a substring test, then the term's regex."""
    lowered = text.lower()
    for category, term, pattern in terms:
        if term.lower() in lowered and pattern.search(text):
            yield category, term


def load_terms(path: Path | None) -> list[tuple[str, str, re.Pattern[str]]]:
    if path is None:
        return []
    terms = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        if not raw.strip() or raw.startswith("#"):
            continue
        category, term = raw.split("\t", 1)
        escaped = re.escape(term)
        # short or account-like terms match as whole words only
        if len(term) <= 5 or category in ("account-local", "person"):
            pattern = re.compile(rf"(?<![A-Za-z0-9]){escaped}(?![A-Za-z0-9])", re.I)
        else:
            pattern = re.compile(escaped, re.I)
        terms.append((category, term, pattern))
    return terms


def generic_hits(
    text: str, *, hosts: bool = True, bare_hosts: bool = True
) -> Iterator[tuple[str, str, str]]:
    """(check, category, match) of the generic checks on one piece of text."""
    if hosts:
        for regex, kind in ((EMAIL, "email"), (URL_HOST, "url")):
            for m in regex.finditer(text):
                host = m.group(1)
                if not is_reserved_host(host):
                    yield "domain", kind, m.group(0) if kind == "email" else host.lower()
        if bare_hosts:
            for m in BARE_HOST.finditer(text):
                host = m.group(1)
                if not is_reserved_host(host):
                    yield "domain", "bare", host.lower()
    for m in IPV4.finditer(text):
        kind = ip_kind(m.group(1))
        if kind:
            yield "ip", kind, m.group(1)
    for m in IPV6.finditer(text):
        candidate = m.group(1)
        if candidate.count(":") >= 2 and re.search(r"[0-9]", candidate):
            kind = ip_kind(candidate)
            if kind:
                yield "ip", kind, candidate
    for m in HOME_PATH.finditer(text):
        yield "path", "home", m.group(0)
    for m in SECRET.finditer(text):
        yield "secret", "key-or-token", m.group(0)[:40]


def scan_text(
    rel: str,
    text: str,
    terms: list[tuple[str, str, re.Pattern[str]]],
    *,
    is_python: bool,
    via: str = "",
) -> Iterator[Hit]:
    spans = python_spans(text) if is_python else None
    host_lines: set[int] | None = None
    if spans is not None:
        host_lines = set()
        for line_no, span in spans:
            for offset, _ in lines_of(span):
                host_lines.add(line_no + offset)
    for line_no, line in lines_of(text):
        for category, term in term_hits(line, terms):
            yield Hit(rel, line_no, "term", category, term, via)
        bare = host_lines is None or line_no in host_lines
        for check, category, match in generic_hits(line, bare_hosts=bare):
            yield Hit(rel, line_no, check, category, match, via)
        if not via:
            for how, decoded in decoded_texts(line):
                for category, term in term_hits(decoded, terms):
                    yield Hit(rel, line_no, "term", category, term, how)
                for check, category, match in generic_hits(decoded):
                    if check in ("domain", "secret"):
                        yield Hit(rel, line_no, check, category, match, how)


def scan(
    root: Path, terms: list[tuple[str, str, re.Pattern[str]]], files: Iterable[Path] | None = None
) -> list[Hit]:
    hits: list[Hit] = []
    for path in files if files is not None else tracked_files(root):
        rel = path.relative_to(root).as_posix()
        for category, term in term_hits(rel, terms):  # file names carry information too
            hits.append(Hit(rel, 0, "term", category, term, "filename"))
        data = path.read_bytes()
        if data[:16] == b"SQLite format 3\x00":
            hits.extend(scan_text(rel, sqlite_text(path), terms, is_python=False, via="sqlite"))
            continue
        hits.extend(scan_text(rel, decode_text(data), terms, is_python=path.suffix == ".py"))
    return list(dict.fromkeys(hits))


# --------------------------------------------------------------------------- #
# Report
# --------------------------------------------------------------------------- #


def summary(hits: list[Hit]) -> str:
    out = [
        "# Personal-information scan",
        "",
        f"{len(hits)} hits in {len({h.path for h in hits})} files.",
        "",
    ]
    by_check: dict[str, list[Hit]] = defaultdict(list)
    for h in hits:
        by_check[h.check].append(h)
    out += ["| Check | Category | Hits | Files |", "|---|---|---:|---:|"]
    for check in sorted(by_check):
        cats: dict[str, list[Hit]] = defaultdict(list)
        for h in by_check[check]:
            cats[h.category].append(h)
        for cat in sorted(cats):
            out.append(
                f"| {check} | {cat} | {len(cats[cat])} | {len({h.path for h in cats[cat]})} |"
            )
    out += ["", "## Files by top-level area", "", "| Area | Hits | Files |", "|---|---:|---:|"]
    areas: dict[str, list[Hit]] = defaultdict(list)
    for h in hits:
        parts = h.path.split("/")
        areas["/".join(parts[:2]) if len(parts) > 2 else parts[0]].append(h)
    for area, items in sorted(areas.items(), key=lambda kv: -len(kv[1])):
        out.append(f"| {area} | {len(items)} | {len({h.path for h in items})} |")
    for check in ("term", "domain", "ip", "path", "secret"):
        values = Counter(
            h.match.lower() if check == "domain" else h.match for h in by_check.get(check, [])
        )
        if not values:
            continue
        files: dict[str, set[str]] = defaultdict(set)
        for h in by_check[check]:
            files[h.match.lower() if check == "domain" else h.match].add(h.path)
        out += [
            "",
            f"## Distinct values: {check} ({len(values)})",
            "",
            "| Value | Hits | Files |",
            "|---|---:|---:|",
        ]
        for value, n in values.most_common():
            out.append(f"| `{value}` | {n} | {len(files[value])} |")
    return "\n".join(out) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument(
        "--terms", type=Path, help="private list of category<TAB>term lines (never committed)"
    )
    parser.add_argument(
        "--out", type=Path, required=True, help="directory for report.json and report.md"
    )
    args = parser.parse_args(argv)
    hits = scan(args.root.resolve(), load_terms(args.terms))
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "report.json").write_text(
        json.dumps([asdict(h) for h in hits], indent=1), encoding="utf-8"
    )
    (args.out / "report.md").write_text(summary(hits), encoding="utf-8")
    print(f"{len(hits)} hits in {len({h.path for h in hits})} files -> {args.out}/report.md")
    return 1 if hits else 0


if __name__ == "__main__":
    sys.exit(main())
