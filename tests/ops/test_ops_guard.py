"""The safety net itself: tests cannot reach the real ntfy topic or the Healthchecks.io check."""

from __future__ import annotations

import pytest

from pyxops import common


def test_a_real_host_is_refused_before_any_connection() -> None:
    with pytest.raises(AssertionError, match="real host"):
        common.send_ntfy("https://ntfy.sh/some-topic", "t", "m")
    with pytest.raises(AssertionError, match="real host"):
        common.ping_healthcheck("https://hc-ping.com/00000000-0000-0000-0000-000000000000")


def test_loopback_and_invalid_names_are_allowed_through() -> None:
    # .invalid never resolves (a normal delivery failure, not the guard); loopback port 9 is refused
    assert common.send_ntfy("https://ntfy.invalid/t", "t", "m", timeout=2) is False
    assert common.ping_healthcheck("http://127.0.0.1:9/ping", timeout=2) is False
