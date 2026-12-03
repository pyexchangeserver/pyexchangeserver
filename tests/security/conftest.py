"""The security verify tests: one file per finding, named after it."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

#: The tests of findings that stay open by decision, by (file under
#: tests/security, test function). Each still fails, which is what it shows, so the suite runs it
#: as a STRICT xfail: when the finding is fixed the test passes, the suite fails with
#: XPASS, and the entry is taken off this list. The other tests of the same files (the controls)
#: run as usual. ``PYX_SEC1_OPEN=1`` runs the open ones as plain tests, to read their failures.
_OPEN = [
    (
        "mail/test_mail_oof_unauthenticated_sender.py",
        "test_oof_does_not_answer_a_sender_that_authenticated_nothing",
        "kept as Exchange does it",
    ),
]
_OPEN_FINDINGS = {f"{path}::{test}": reason for path, test, reason in _OPEN}
_HERE = Path(__file__).parent


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    files_seen: set[str] = set()
    keys_seen: set[str] = set()
    for item in items:
        try:
            relative = Path(item.path).relative_to(_HERE).as_posix()
        except ValueError:
            continue
        files_seen.add(relative)
        key = f"{relative}::{getattr(item, 'originalname', item.name)}"
        if key not in _OPEN_FINDINGS:
            continue
        keys_seen.add(key)
        if os.environ.get("PYX_SEC1_OPEN") != "1":
            item.add_marker(
                pytest.mark.xfail(strict=True, reason=f"open finding {_OPEN_FINDINGS[key]}")
            )
    # A renamed or deleted test would leave its finding silently unwatched: refuse that.
    lost = [
        key for key in _OPEN_FINDINGS if key.split("::")[0] in files_seen and key not in keys_seen
    ]
    if lost and not config.getoption("keyword") and not config.getoption("markexpr"):
        raise pytest.UsageError(
            f"tests/security/conftest.py names open findings no test has: {lost}"
        )
