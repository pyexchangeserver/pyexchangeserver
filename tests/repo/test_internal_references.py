"""No file points at a document or a record that is not in the repository.

The project was developed with internal planning documents (specifications per piece of work, a
decision log, a backlog) that are not published. Comments, docstrings and messages state their
reasons in place; they do not cite those documents, their decision numbers or their work-item ids,
which mean nothing without them. A path in the text (``docs/...``, ``tests/...``) must exist.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]


#: Data, not prose: vendored files, Microsoft's schemas, recordings, the lock file.
SKIPPED = re.compile(
    r"^(?:tests/schemas/(?:eas|ews|ews-spec)/|src/pyexchangeserver/web/static/vendor/|tests/fixtures/legacy_world\.sqlite$)"
    r"|\.(?:jsonl|xsd|sqlite|lock|png|ico|svg)$"
)

#: Matches that are not citations: (file, matched text). Text a program prints, quoted in a test.
NOT_CITATIONS = frozenset(
    {
        ("tests/ops/test_ops_drill.py", "item 0"),
        ("tests/ops/test_ops_rehearsal.py", "item 7"),
        ("tests/ops/test_ops_rehearsal.py", "items 0"),
        ("tests/calendaring/test_place_in_window.py", "item 7"),
        ("tests/ews/test_ews_querystring.py", "item 0"),
        ("tests/ews/test_ews_querystring.py", "item 1"),
        ("tests/ews/test_ews_querystring.py", "item 2"),
        ("scripts/send1_measure/README.md", "item 123"),
        ("scripts/send1_measure/analyze.py", "item 123"),
    }
)

INTERNAL_DOC = re.compile(
    r"\b(?:BACKLOG|DECISION_LOG|DEV_LOGS|DEVICE_FINDINGS|DEVICE_TEST_PLAN|AGENT_ONBOARDING"
    r"|DEPLOY_AND_BUILD_PLAN|NEXT_SESSION_GOAL|P0_CAPTURES|CAMPAIGN_[A-Z0-9_]+|PHASE\d_[A-Z_]+)\b"
)
DECISION = re.compile(r"(?<![\w-])D-\d{1,3}(?!\d)|\bD-20\d\d-\d\d-\d\d-\d+\b")
WORK_ITEM = re.compile(
    r"\b(?:SEND|SEC|SHARE|WEB|ADMIN|ADM|TIDY|HARD|DOCKER|IMAP|EMPTY|ALIAS|OPS|AUTH|MAIL|DOS|CONTENT"
    r"|PARSE|XEWS|XEAW|CERT|NOISE|OBS|MEM|PR|DF|RP|A[1-9])-(?:NEW-)?\d+[a-z]?\b"
    r"|\b[Cc]ampaigns?\b|\bStage [0-9][a-z]?\b|\bitems? [0-9]+(?:-[0-9]+)?[a-z]?\b"
    r"|\bbundle (?:[A-Z][A-Z0-9-]*\d|[a-z]\d+[a-z]?|[A-Z])\b|\bhotfix H-\d\b"
    # audit keys and work-item ids of the planning documents (K47, r6i-17, web1-02, R5-A, B14 M3)
    r"|\bK\d{2,3}\b|\br6[a-z]-\d+[a-z]?\b|\b(?:web|share|send)1-\d+\b|\bR[2-6]-[A-Z]\b"
    r"|\bB\d{1,2} [MK]\d+\b"
    # pointers into the specifications of the web work, its audits and its team lanes
    r"|\bspec(?:'s)? (?:§|O\d)|\baudit(?: key)? [A-Z]\d+\b|\bStage [A-Z]\b"
    r"|\b(?:Mail|Calendar|PIM|Web|Contacts|Admin|Reminders|Notes) lane\b"
)
PATH = re.compile(
    r"(?<![\w/.<-])((?:docs|deployment|tests|src|scripts|interop|migrations)/[\w./-]*\w)"
)


def _tracked() -> list[str]:
    out = subprocess.run(["git", "ls-files"], cwd=REPO, capture_output=True, text=True, check=True)
    return [
        name
        for name in out.stdout.splitlines()
        if (REPO / name).is_file() and not SKIPPED.search(name)
    ]


def _path_exists(text: str) -> bool:
    if any(ch in text for ch in "*?"):
        return True
    candidate = REPO / text
    if candidate.exists() or candidate.with_suffix("").exists():
        return True
    # A module path with an attribute: tests/support/schema_validation.eas_to_xml
    module = candidate.with_suffix("")
    return module.with_name(module.name + ".py").exists()


def _glob_matches(text: str) -> bool:
    """A path pattern (``tests/eas/test_eas_*.py``) names at least one file."""
    return any(REPO.glob(text))


def references(name: str, text: str) -> list[str]:
    """``path:line: match`` of each reference in one file."""
    found = []
    for number, line in enumerate(text.splitlines(), 1):
        for regex in (INTERNAL_DOC, DECISION, WORK_ITEM):
            found += [
                f"{name}:{number}: {m.group(0)}"
                for m in regex.finditer(line)
                if (name, m.group(0)) not in NOT_CITATIONS
            ]
        for m in PATH.finditer(line):
            rest = line[m.end() :]
            if rest.startswith("*"):  # a pattern: it must match something
                tail = re.match(r"[\w*./-]*", rest)
                pattern = (m.group(1) + (tail.group(0) if tail else "")).rstrip(".")
                if not _glob_matches(pattern):
                    found.append(f"{name}:{number}: {pattern} (matches nothing)")
            elif not _path_exists(m.group(1)):
                found.append(f"{name}:{number}: {m.group(1)} (missing)")
    return found


def all_references() -> list[str]:
    found: list[str] = []
    for name in _tracked():
        if name == "tests/repo/test_internal_references.py":
            continue
        try:
            text = (REPO / name).read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        found += references(name, text)
    return found


def test_no_file_cites_an_internal_document_or_work_item() -> None:
    found = all_references()
    assert not found, f"{len(found)} references, first 40:\n" + "\n".join(found[:40])


def test_every_allowed_match_is_still_there() -> None:
    """An entry of NOT_CITATIONS whose text is gone from its file comes off the list."""
    for name, text in sorted(NOT_CITATIONS):
        assert text in (REPO / name).read_text(encoding="utf-8"), f"{name}: {text!r} is gone"


@pytest.mark.parametrize(
    ("line", "hits"),
    [
        ("see docs/BACKLOG.md", 2),
        ("(SEND-1 Stage 2, item 2-23)", 3),
        ("decided in D-230", 1),
        ("RFC 5321 section 4.5.3.1", 0),
        ("b'%PDF-1.4'", 0),
        ('"S-1-5-21-1"', 0),
        ("UTF-8 and SHA-256", 0),
        ("bundle HARD-1", 1),
        ("tests/repo/test_internal_references.py", 0),
        ("tests/support/schema_validation.eas_to_xml", 0),
        ("tests/support/no_such_module.helper", 1),
        ("pytest tests/eas/test_eas_*.py tests/eas/test_nothing_*.py", 1),
        ("ordered like every other iTIP message (K47)", 1),
        ("# r6i-17: per-operation status edges", 1),
        ("web1-02 and share1-06", 2),
        ("B14 M3, R5-A", 2),
        ("a 4096-bit key, K-1 of N", 0),
        ("no framework (spec §2.8)", 1),
        ("the Bcc list (audit W6)", 1),
        ("owned by the Mail lane", 1),
        ('match="stage B failed"', 0),
    ],
)
def test_the_patterns(line: str, hits: int) -> None:
    assert len(references("x", line)) == hits
