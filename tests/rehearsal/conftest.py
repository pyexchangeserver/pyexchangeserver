"""The first-run rehearsal is slow and starts real processes: it runs only when asked for
(``PYX_REHEARSAL=1 uv run pytest tests/rehearsal``)."""

from __future__ import annotations

import os

import pytest


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if os.environ.get("PYX_REHEARSAL") == "1":
        return
    skip = pytest.mark.skip(reason="the first-run rehearsal: set PYX_REHEARSAL=1 to run it")
    for item in items:
        if "tests/rehearsal" in str(item.fspath).replace("\\", "/"):
            item.add_marker(skip)
