"""The admin IP allow-list: proxy-aware, hot, 404 outside, refuses a list
that locks out the saver."""

from __future__ import annotations

from typing import Any

import pytest

from pyexchangeserver.adminops import allowlist, settings
from pyexchangeserver.authlimit import AuthRateLimiter
from pyexchangeserver.config import Config
from pyexchangeserver.httpguard import HttpAuthGuard, parse_trusted_proxies
from pyexchangeserver.store import session_scope
from pyexchangeserver.web.core.app import ADMIN_GATE_KEY

from ..harness import WebFactory, WebHarness, dev_config
from .support import Admin, make_admin, open_window
from .test_gate import PROBES

INSIDE = "203.0.113.9"
OUTSIDE = "198.51.100.7"


def _guard() -> HttpAuthGuard:
    return HttpAuthGuard(AuthRateLimiter(), parse_trusted_proxies(["127.0.0.1"]))


def _store(harness: WebHarness, value: str) -> None:
    with session_scope(harness.factory) as session:
        settings.put(session, "ADMIN_ALLOW_IPS", value)


def _clear(harness: WebHarness) -> None:
    with session_scope(harness.factory) as session:
        settings.allow_list_clear(session)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


async def _admin(make_web: WebFactory, **kwargs: Any) -> tuple[Admin, Clock]:
    admin = await make_admin(make_web, routes=PROBES, **kwargs)
    clock = Clock()
    admin.harness.app[ADMIN_GATE_KEY].clock = clock
    open_window(admin.harness, admin.id_hash)
    return admin, clock


async def _get(admin: Admin, path: str, via: str | None):  # noqa: ANN202
    headers = {"X-Real-IP": via} if via else {}
    return await admin.browser.get(path, headers=headers, allow_redirects=False)


async def test_an_empty_list_lets_everyone_reach_the_gate(make_web: WebFactory) -> None:
    admin, _ = await _admin(make_web, guard=_guard())
    assert (await _get(admin, "/admin/_probe", OUTSIDE)).status == 200


async def test_outside_the_list_is_the_plain_404_even_when_elevated(make_web: WebFactory) -> None:
    admin, _ = await _admin(make_web, guard=_guard())
    _store(admin.harness, "203.0.113.0/24, 2001:db8::/32")
    assert (await _get(admin, "/admin/_probe", INSIDE)).status == 200
    assert (await _get(admin, "/admin/_probe", "2001:db8::5")).status == 200
    outside = await _get(admin, "/admin/_probe", OUTSIDE)
    nothing = await _get(admin, "/no-such-page-here", OUTSIDE)
    assert outside.status == nothing.status == 404
    assert await outside.text() == await nothing.text()
    for path in ("/admin", "/admin/elevate", "/admin/confirm"):
        assert (await _get(admin, path, OUTSIDE)).status == 404, path


async def test_the_list_is_judged_on_the_proxy_aware_address_not_the_socket(
    make_web: WebFactory,
) -> None:
    """The socket peer is the proxy (127.0.0.1): only the forwarded address counts."""
    admin, _ = await _admin(make_web, guard=_guard())
    _store(admin.harness, "127.0.0.1")
    assert (await _get(admin, "/admin/_probe", OUTSIDE)).status == 404
    _store(admin.harness, OUTSIDE)
    admin.harness.app[ADMIN_GATE_KEY].forget_allow_list()
    assert (await _get(admin, "/admin/_probe", OUTSIDE)).status == 200


async def test_an_unusable_forwarded_address_matches_no_list(make_web: WebFactory) -> None:
    admin, _ = await _admin(make_web, guard=_guard())
    _store(admin.harness, "203.0.113.0/24")
    for junk in ("not-an-ip", "999.1.1.1", "203.0.113.9, 1.2.3.4 evil"):
        assert (await _get(admin, "/admin/_probe", junk)).status == 404, junk


async def test_without_a_trusted_proxy_the_sockets_own_peer_is_judged(
    make_web: WebFactory,
) -> None:
    admin, _ = await _admin(make_web)  # the inert guard: the peer is 127.0.0.1
    _store(admin.harness, "127.0.0.0/8")
    assert (await _get(admin, "/admin/_probe", None)).status == 200
    _store(admin.harness, INSIDE)
    admin.harness.app[ADMIN_GATE_KEY].forget_allow_list()
    assert (await _get(admin, "/admin/_probe", None)).status == 404


async def test_the_list_is_hot_a_short_cache_then_no_restart(make_web: WebFactory) -> None:
    admin, clock = await _admin(make_web, guard=_guard())
    assert (await _get(admin, "/admin/_probe", OUTSIDE)).status == 200
    _store(admin.harness, INSIDE)
    assert (await _get(admin, "/admin/_probe", OUTSIDE)).status == 200  # still the cached answer
    clock.now += 6
    assert (await _get(admin, "/admin/_probe", OUTSIDE)).status == 404  # re-read: no restart
    _clear(admin.harness)  # root's way back in
    clock.now += 6
    assert (await _get(admin, "/admin/_probe", OUTSIDE)).status == 200


async def test_forgetting_the_list_applies_a_change_at_once(make_web: WebFactory) -> None:
    admin, _ = await _admin(make_web, guard=_guard())
    assert (await _get(admin, "/admin/_probe", OUTSIDE)).status == 200
    _store(admin.harness, INSIDE)
    admin.harness.app[ADMIN_GATE_KEY].forget_allow_list()
    assert (await _get(admin, "/admin/_probe", OUTSIDE)).status == 404


async def test_the_env_file_wins_over_the_stored_list(
    make_web: WebFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYEXCHANGE_ADMIN_ALLOW_IPS", INSIDE)
    config = dev_config(web_dev=True, admin_allow_ips=(f"{INSIDE}/32",))
    admin, _ = await _admin(make_web, guard=_guard(), config=config)
    assert (await _get(admin, "/admin/_probe", INSIDE)).status == 200
    assert (await _get(admin, "/admin/_probe", OUTSIDE)).status == 404


async def test_a_list_does_not_open_anything_to_a_non_admin_inside_it(
    make_web: WebFactory,
) -> None:
    admin, _ = await _admin(make_web, guard=_guard())
    _store(admin.harness, INSIDE)
    bob = admin.harness.add_user("bob@example.invalid")
    response = await admin.harness.browser(bob).get(
        "/admin/_probe", headers={"X-Real-IP": INSIDE}, allow_redirects=False
    )
    assert response.status == 404


# -- the validator the settings panel calls --------------------------------------------------


def test_a_list_that_excludes_the_current_client_is_refused() -> None:
    with pytest.raises(settings.SettingsError, match="lock you out"):
        allowlist.check_proposal("198.51.100.0/24", INSIDE)
    with pytest.raises(settings.SettingsError, match="lock you out"):
        allowlist.check_proposal("198.51.100.0/24", "")


def test_a_list_that_includes_the_client_is_normalised_and_accepted() -> None:
    assert allowlist.check_proposal("203.0.113.9, 198.51.100.0/24", INSIDE) == (
        "203.0.113.9/32,198.51.100.0/24"
    )
    assert allowlist.check_proposal("2001:db8::/32", "2001:db8::1") == "2001:db8::/32"


def test_an_empty_list_is_always_accepted_it_means_everyone() -> None:
    assert allowlist.check_proposal("", "") == ""
    assert allowlist.check_proposal("  ", INSIDE) == ""


def test_a_list_with_garbage_is_refused() -> None:
    for raw in ("not-an-ip", "203.0.113.9, nope", "1.2.3.4/99", "1.2.3.4\n5.6.7.8"):
        with pytest.raises(settings.SettingsError):
            allowlist.check_proposal(raw, INSIDE)


def test_contains_reads_a_mapped_ipv4_as_the_ipv4_address() -> None:
    assert allowlist.contains(("203.0.113.0/24",), "::ffff:203.0.113.9")
    assert not allowlist.contains(("203.0.113.0/24",), "::ffff:198.51.100.7")
    assert allowlist.contains((), "anything at all")
    assert not allowlist.contains(("203.0.113.0/24",), "")


def test_the_config_field_and_the_hot_list_use_one_parser() -> None:
    config = Config.from_env({"ADMIN_ALLOW_IPS": "203.0.113.9,2001:db8::/32"})
    assert config.admin_allow_ips == allowlist.networks_of("203.0.113.9,2001:db8::/32")
