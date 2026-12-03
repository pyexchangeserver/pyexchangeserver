"""No file names a real person, mailbox, host, address or secret.

Examples and test data use the reserved names (``example.org``, ``example.com``, ``example.net``,
``*.example``, ``*.test``, ``*.invalid``) and the documentation address ranges (192.0.2.0/24,
198.51.100.0/24, 203.0.113.0/24, 2001:db8::/32). The checks are the generic half of
``scripts/pii_scan.py`` and need no secret: an e-mail domain or URL host that is not reserved must
be a public service the code names on purpose (:data:`PUBLIC_NAMES`); an IP address that is globally
routable must be a well-known public one (:data:`PUBLIC_ADDRESSES`); no home directory path and no
private key or access token of a known format appears, beyond the placeholders listed.

The release work also runs the scanner with a private list of the names that must never appear;
that list is not in the repository, because a list of forbidden names is itself the information.
"""

from __future__ import annotations

import ipaddress
import re
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))

import pii_scan  # noqa: E402  (a script, not a package)

#: Third-party files kept byte for byte (their own licences; see VENDOR.md).
VENDORED = ("src/pyexchangeserver/web/static/vendor/",)

#: Public names the code, its tests and its docs name on purpose: protocol namespaces, standards
#: bodies, package indexes, the mail providers whose behaviour the server meets, and the short
#: made-up domains of parser tests (``a.com``, ``x.org``), which name no one.
PUBLIC_NAMES = frozenset(
    [
        "schemas.microsoft.com",
        "schemas.xmlsoap.org",
        "www.w3.org",
        "w.org",
        "www.unicode.org",
        "datatracker.ietf.org",
        "dmarc.org",
        "learn.microsoft.com",
        "join.microsoft.com",
        "microsoft.com",
        "www.microsoft.com",
        "www.contoso.com",
        "outlook.com",
        "gmail.com",
        "google.com",
        "support.google.com",
        "yahoo.com",
        "maps.apple.com",
        "zoom.us",
        "pypi.org",
        "keepachangelog.com",
        "semver.org",
        "docs.astral.sh",
        "files.pythonhosted.org",
        "github.com",
        "raw.githubusercontent.com",
        "astral.sh",
        "docs.docker.com",
        "apache.org",
        "www.apache.org",
        "spamassassin.apache.org",
        "rspamd.com",
        "acme-v02.api.letsencrypt.org",
        "acme-staging-v02.api.letsencrypt.org",
        "ntfy.sh",
        "marketplace.visualstudio.com",
        "healthchecks.io",
        "hc-ping.com",
        "s3.eu-central-1.amazonaws.com",
        "paypal.com",
        "bank.com",
        "evil.com",
        "netnoteinc.com",
        "ext.com",
        "domain.tld",
        "a.com",
        "b.com",
        "c.com",
        "d.com",
        "x.com",
        "y.com",
        "z.com",
        "b.net",
        "x.net",
        "y.net",
        "x.org",
        "y.org",
        "z.org",
        "b.cx",
        "y.zz",
        "y.z.txt",
        "example.cn",
        "example.de",
        "example.jp",
        "example.pl",
        "example.se",
    ]
)

#: Globally routable addresses the tests and code use on purpose: public resolvers, the address
#: example.com has, a Google mail host, and two addresses just outside the documentation ranges.
PUBLIC_ADDRESSES = frozenset(
    [
        "1.1.1.1",
        "8.8.8.8",
        "8.8.4.4",
        "9.9.9.9",
        "208.67.222.222",
        "2606:4700:4700::1111",
        "2606:4700::1111",
        "2606:4700::5",
        "2001:4860:4860::8888",
        "93.184.216.34",
        "93.184.216.0",
        "2606:2800:220:1:248:1893:25c8:1946",
        "2606:2800:220:1::1",
        "142.250.1.26",
        "209.85.220.41",
        "14.5.168.192",
        "203.0.114.1",
        "2001:db9::1",
    ]
)

#: Placeholders that look like secrets or paths: (file, text).
PLACEHOLDERS = frozenset(
    {
        ("scripts/pii_scan.py", "/root/"),
        ("tests/mail/test_tnef.py", "C:\\\\Users\\\\bob"),
        ("tests/ops/conftest.py", "-----BEGIN PRIVATE KEY-----"),
        ("tests/ops/conftest.py", "AKIATESTACCESSKEY123"),
        ("tests/ops/test_ops_admin_helper_verbs.py", "AKIATESTACCESSKEY123"),
        ("tests/ops/test_ops_config_backup.py", "AKIATESTACCESSKEY123"),
        ("tests/ops/test_ops_drill.py", "AKIATESTACCESSKEY123"),
    }
)

#: A dotted quad of small numbers is a section of a specification ("[MS-ASCMD] 2.2.3.110").
_SECTION = re.compile(r"[1-9]\.\d{1,2}\.\d{1,2}\.\d{1,3}")


def _files() -> list[Path]:
    return [
        f
        for f in pii_scan.tracked_files(REPO)
        if not f.relative_to(REPO).as_posix().startswith(VENDORED)
        and f.name != "test_no_personal_data.py"
    ]


def findings(rel: str, text: str) -> list[str]:
    out: list[str] = []
    for number, line in enumerate(text.splitlines(), 1):
        for check, _category, match in pii_scan.generic_hits(line, bare_hosts=False):
            where = f"{rel}:{number}: {match}"
            if check == "domain":
                if match.lower().split("@")[-1] not in PUBLIC_NAMES:
                    out.append(where)
            elif check == "ip":
                address = ipaddress.ip_address(match)
                section = address.version == 4 and _SECTION.fullmatch(match)
                if address.is_global and match not in PUBLIC_ADDRESSES and not section:
                    out.append(where)
            elif (rel, match) not in PLACEHOLDERS:
                out.append(where)
        # a name can hide in an encoded form: base64, an RFC 2047 word, QP or percent escapes
        hidden: dict[str, str] = {}
        for how, decoded in pii_scan.decoded_texts(line):
            for check, _category, match in pii_scan.generic_hits(decoded, bare_hosts=False):
                if check == "domain" and match.lower().split("@")[-1] not in PUBLIC_NAMES:
                    hidden.setdefault(match, how)
        out += [f"{rel}:{number}: {match} (in {how})" for match, how in hidden.items()]
    return out


def test_no_file_names_a_real_person_host_address_or_secret() -> None:
    found: list[str] = []
    for path in _files():
        rel = path.relative_to(REPO).as_posix()
        data = path.read_bytes()
        if data[:16] == b"SQLite format 3\x00":
            text = pii_scan.sqlite_text(path)
        else:
            text = pii_scan.decode_text(data)
        found += findings(rel, text)
    assert not found, f"{len(found)} findings, first 40:\n" + "\n".join(found[:40])


@pytest.mark.parametrize(
    ("line", "count"),
    [
        ("mail to alex@example.org or a@alias.test", 0),
        ("mail to someone@real-domain.co", 1),
        ("see https://docs.real-company.io/x", 1),
        ("the box at 203.0.113.25 and 2001:db8::1", 0),
        ("the box at 95.217.0.1", 1),
        ("[MS-ASCMD] 2.2.3.110 and 3.1.4.1", 0),
        ("a shared 100.64.0.1 address", 0),
        ("cd /home/someone/project", 1),
        ("key ghp_" + "a" * 36, 1),
        ("From: =?utf-8?q?y=40real-domain=2Eco?= <a@example.org>", 1),  # an encoded word
        ("From: =?utf-8?b?eUByZWFsLWRvbWFpbi5jbw==?= <a@example.org>", 1),
        ("display=3D y=40real-domain=2Eco", 1),  # quoted-printable
        ("next=%2Fmail%3Fto%3Dy%40real-domain.co", 1),  # percent escapes
        ("From: =?utf-8?q?a=40example=2Enet?= <a@example.org>", 0),
    ],
)
def test_the_checks(line: str, count: int) -> None:
    assert len(findings("x", line)) == count
