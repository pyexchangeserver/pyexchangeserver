"""docs/configuration.md lists every setting the code reads, and the listing is up to date."""

from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))

import settings_reference  # noqa: E402  (a script, not a package)


def _documented() -> str:
    text = (REPO / "docs" / "configuration.md").read_text(encoding="utf-8")
    start, end = settings_reference.START, settings_reference.END
    return text.split(start, 1)[1].split(end, 1)[0].strip()


def test_every_setting_the_code_reads_is_described() -> None:
    assert settings_reference.problems() == []


def test_the_reference_is_up_to_date() -> None:
    assert _documented() == settings_reference.reference(), (
        "docs/configuration.md is out of date: "
        "run `uv run python scripts/settings_reference.py --write`"
    )


def test_every_panel_setting_is_an_environment_setting() -> None:
    from pyexchangeserver.adminops import settings

    names = set(settings_reference.env_names())
    assert set(settings.KNOWN) <= names
