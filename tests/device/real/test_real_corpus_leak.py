"""The committed real-recording transcripts hold nothing the capture they came from held.

``make_real_corpus.py`` refuses to write a transcript with a forbidden token in it, but that
needs the raw capture. Two checks stand without it:

* an always-on allowlist: every address, host and display name in a transcript is a placeholder or
  a protocol word, and the generic checks of ``scripts/pii_scan.py`` find nothing;
* the salted-hash check, which runs when ``PYX_FORBIDDEN_HASHES`` names the hash list the generator
  wrote with ``--hashes`` (kept outside the repository; see :mod:`replay.leakcheck`).

Never weaken a check to make a transcript pass: a failure means a file under ``corpus_real/``
carries personal data. Regenerate it with the sanitiser fixed.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from pathlib import Path

import pytest

from replay import leakcheck
from replay.sanitise import OWN_DOMAIN, OWN_MAILBOX, PLACEHOLDER_DOMAIN
from replay.transcript import discover

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))
import pii_scan  # noqa: E402  (a script, not a package)

REAL_DIR = Path(__file__).parent / "corpus_real"
TRANSCRIPTS = discover(REAL_DIR)
_ADDRESS = re.compile(r"[\w.+'-]+@[\w-]+(?:\.[\w-]+)+")
_HOST = re.compile(r"(?<![\w@.-])(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,}\b")
_HASHES = os.environ.get("PYX_FORBIDDEN_HASHES")
_NEEDS_HASHES = pytest.mark.skipif(
    not (_HASHES and Path(_HASHES).is_file()),
    reason="PYX_FORBIDDEN_HASHES does not name the hash list the generator writes with "
    "--hashes (it needs the raw capture, so it lives outside the repository)",
)
#: Display names are a placeholder or a word of the protocols.
_PLACEHOLDER_NAME = re.compile(r"Person \d+")
_FILE_SUFFIXES = {"ics", "txt", "xml", "json", "jsonl", "html", "eml", "msg", "dat"}


#: Dotted protocol words that look like host names: the EWS endpoint, the EAS media type and the
#: message classes (``IPM.Note``, ``IPF.Appointment``...).
_PROTOCOL_WORDS = {"exchange.asmx", "vnd.ms-sync.wbxml"}


def _reserved(host: str) -> bool:
    low = host.lower()
    return (
        low in _PROTOCOL_WORDS
        or low.startswith(("ipm.", "ipf."))
        or pii_scan.is_reserved_host(low)
        or low.rsplit(".", 1)[-1] in _FILE_SUFFIXES
        or low in {OWN_DOMAIN, PLACEHOLDER_DOMAIN}
    )


def _loaded() -> tuple[bytes, set[str]]:
    assert _HASHES
    return leakcheck.load_hashes(Path(_HASHES))


def test_the_real_corpus_exists() -> None:
    assert TRANSCRIPTS, f"no real transcripts in {REAL_DIR}"
    assert not (REAL_DIR / "forbidden-hashes.json").exists(), "the hash list stays out of the repo"


@_NEEDS_HASHES
def test_the_hash_list_is_a_real_one() -> None:
    salt, hashes = _loaded()
    assert len(salt) >= 16
    assert len(hashes) > 100, "a capture has far more identifying tokens than this"


@pytest.mark.parametrize("path", TRANSCRIPTS, ids=lambda p: p.stem)
@_NEEDS_HASHES
def test_no_forbidden_token_survives(path: Path) -> None:
    salt, hashes = _loaded()
    found = leakcheck.leaked(leakcheck.tokens_of_file(path), salt, hashes)
    assert not found, (
        f"{path.name} still holds {len(found)} token(s) of the raw capture (their hashes are on "
        "the forbidden list); fix the sanitiser and regenerate"
    )


@pytest.mark.parametrize("path", TRANSCRIPTS, ids=lambda p: p.stem)
def test_only_placeholder_identities_whatever_the_capture_was(path: Path) -> None:
    """The allowlist half, with no hash list: addresses, hosts, names and the generic PII checks."""
    for number, line in enumerate(path.read_text("utf-8").splitlines(), start=1):
        record = json.loads(line)
        where = f"{path.name}:{number}"
        for text in leakcheck.strings_of_record(record):
            for address in _ADDRESS.findall(text):
                domain = address.lower().rpartition("@")[2]
                assert address.lower() == OWN_MAILBOX or domain in {
                    OWN_DOMAIN,
                    PLACEHOLDER_DOMAIN,
                }, f"{where}: an address that is not a placeholder"
            for host in _HOST.findall(text):
                assert _reserved(host), f"{where}: a host that is not reserved ({len(host)} chars)"
            for check, category, _match in pii_scan.generic_hits(text):
                assert check not in {"domain", "secret", "path"} or (
                    check == "domain" and category == "bare"
                ), f"{where}: the generic PII check {check}/{category} fires"
        meta = record.get("transcript") or {}
        for address, name in (meta.get("display_names") or {}).items():
            assert address.lower() == OWN_MAILBOX or address.endswith("@" + PLACEHOLDER_DOMAIN)
            assert _PLACEHOLDER_NAME.fullmatch(name), (
                f"{where}: a display name that is not a placeholder"
            )


@pytest.mark.parametrize("path", TRANSCRIPTS, ids=lambda p: p.stem)
def test_only_placeholder_addresses_and_normalised_ids(path: Path) -> None:
    """Independent of the hash list: shapes that must hold whatever the capture contained."""
    for number, line in enumerate(path.read_text("utf-8").splitlines(), start=1):
        record = json.loads(line)
        for text in leakcheck.strings_of_record(record):
            for address in _ADDRESS.findall(text):
                ok = address.lower() == OWN_MAILBOX or address.endswith("@" + PLACEHOLDER_DOMAIN)
                assert ok, f"{path.name}:{number}: an address that is not a placeholder"
        if "v" not in record:
            continue
        assert record["mailbox"] == OWN_MAILBOX
        assert record["ts"].startswith("2026-07-31T10:00:00"), "real timestamps are replaced"
        assert record["duration_ms"] == 0
        assert record["response_headers"] == {}
        headers = {name.lower(): value for name, value in record["request_headers"].items()}
        assert not {"authorization", "cookie"} & set(headers), "credentials never enter a file"
        assert headers.get("x-ms-policykey", "0") == "0"
        device = (record.get("eas") or {}).get("device_id")
        if device is not None:
            assert re.fullmatch(r"PYXDEVICE\d{4}", device), "device ids are normalised"


@pytest.mark.parametrize("path", TRANSCRIPTS, ids=lambda p: p.stem)
def test_the_metadata_says_what_this_is(path: Path) -> None:
    meta = json.loads(path.read_text("utf-8").splitlines()[0])["transcript"]
    assert meta["synthetic"] is False
    assert meta["sanitised"] is True
    for key in ("name", "client", "mirrors", "description", "sources", "captured"):
        assert meta.get(key), f"{path.name}: metadata lacks {key}"
    assert meta["name"] == path.stem


def test_the_hash_list_holds_no_plain_token_and_the_check_catches_a_planted_one() -> None:
    """Positive control for the machinery (so a silently broken checker cannot pass the corpus)."""
    salt = hashlib.sha256(b"control").digest()[:16]
    secret = "zebra.quartz@secret.example"
    hashes = {leakcheck.hash_token(token, salt) for token in leakcheck.tokens_of_text(secret)}
    line = json.dumps({"mailbox": "x", "note": f"mail from {secret} about quartz"})
    found = leakcheck.leaked(leakcheck.tokens_of_lines([line]), salt, hashes)
    assert {"zebra", "quartz", "zebra.quartz@secret.example"} <= set(found)
    clean = json.dumps({"mailbox": "x", "note": "nothing personal here"})
    assert leakcheck.leaked(leakcheck.tokens_of_lines([clean]), salt, hashes) == []


@_NEEDS_HASHES
def test_the_hash_list_holds_hashes_not_addresses() -> None:
    assert _HASHES
    _, committed = _loaded()
    assert re.fullmatch(r"[0-9a-f]{32}", next(iter(committed)))
    assert "@" not in Path(_HASHES).read_text("utf-8"), "the list must hold hashes, not addresses"
