"""Every admin web test runs with an ABSENT fake helper unless it installs its own: a test must
never reach the real ``/run/pyx-admin-helper.sock`` of the machine it runs on."""

from __future__ import annotations

import pytest

from pyexchangeserver.web.apps.admin import helper_access

from .domains_support import dns  # noqa: F401 - a fixture, found by name in the test modules
from .fake_helper import FakeHelper


@pytest.fixture(autouse=True)
def helper(monkeypatch: pytest.MonkeyPatch) -> FakeHelper:
    fake = FakeHelper(absent=True)
    monkeypatch.setattr(helper_access, "helper_client", lambda: fake)
    return fake
