"""THIRD_PARTY.md lists every package a server install runs on, with a licence that fits MIT."""

from __future__ import annotations

import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))

import third_party  # noqa: E402  (a script, not a package)

#: Licences (or their spellings in package metadata) that fit an MIT-licensed project.
FITTING = re.compile(
    r"^(?:MIT|MIT-0|MIT License|BSD.*|ISC|0BSD|Apache.*|Python Software Foundation License|PSF-2.0"
    r"|MPL-2\.0|Unicode-3\.0)"
    r"(?:\s+(?:AND|OR)\s+(?:MIT|BSD-\d-Clause|PSF-2\.0|Apache-2\.0))*$"
)


def _documented() -> str:
    text = (REPO / "THIRD_PARTY.md").read_text(encoding="utf-8")
    return text.split(third_party.START, 1)[1].split(third_party.END, 1)[0].strip()


def test_the_package_table_is_up_to_date() -> None:
    assert _documented() == third_party.table(), (
        "THIRD_PARTY.md is out of date: run `uv run python scripts/third_party.py --write`"
    )


def test_every_licence_fits_mit() -> None:
    rows = [line.split("|")[1:4] for line in _documented().splitlines()[2:]]
    misfits = [
        (name.strip(), lic.strip()) for name, _v, lic in rows if not FITTING.match(lic.strip())
    ]
    assert not misfits, f"review these licences before shipping: {misfits}"
