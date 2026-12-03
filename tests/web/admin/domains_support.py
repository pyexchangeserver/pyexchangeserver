"""Helpers of the Domains panel tests: a server whose DNS is a fake table, a domain added the way a
browser adds it, and the records a domain needs published in that fake."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from adminops.fake_dns import FakeResolver
from adminops.test_dnscheck import good_dns
from pyexchangeserver.adminops.dnscheck import DnsChecker, DomainSpec, answer_txt
from pyexchangeserver.store import session_scope
from pyexchangeserver.store.models import MailDomain, ServerSetting
from pyexchangeserver.web.apps.admin import domains as domains_module
from pyexchangeserver.web.apps.admin import domains_model

from ..harness import WebFactory, WebHarness, dev_config
from .support import Admin, make_ready_admin, post

IPV4 = "203.0.113.10"
IPV6 = "2001:db8::10"


class Dns:
    """The fake resolver every checker of the app under test asks."""

    def __init__(self) -> None:
        self.fake = FakeResolver()


@pytest.fixture
def dns(monkeypatch: pytest.MonkeyPatch) -> Dns:
    """The panel's checker, built on a fake resolver and no cache (no test ever reaches the net)."""
    holder = Dns()
    monkeypatch.setattr(
        domains_module, "default_checker", lambda: DnsChecker(holder.fake, cache_seconds=0)
    )
    return holder


async def domains_admin(
    make_web: WebFactory, tmp_path: Path, *, sudo: bool = True, **config: Any
) -> Admin:
    """A ready admin in a server whose DKIM keys go under ``tmp_path`` and whose wizard answers
    say where the mail server is (example.com is the main domain's name there)."""
    values: dict[str, Any] = {
        "dkim_dir": tmp_path / "dkim",
        "helo_name": "mail.example.com",
        "inbound_auth_enabled": True,
    }
    values.update(config)
    (tmp_path / "dkim").mkdir(exist_ok=True)
    admin = await make_ready_admin(make_web, sudo=sudo, config=dev_config(**values))
    with session_scope(admin.harness.factory) as session:
        # (the helper made a row for the admin's own example.invalid; the ids here start at 1)
        for row in session.scalars(select(MailDomain)):
            session.delete(row)
        session.add(
            ServerSetting(
                key="setup_domain",
                value=json.dumps(
                    {
                        "domain": "example.com",
                        "mail_host": "mail.example.com",
                        "webmail_host": "webmail.example.com",
                        "ipv4": IPV4,
                        "ipv6": IPV6,
                    }
                ),
            )
        )
    return admin


def domain_row(harness: WebHarness, name: str) -> MailDomain | None:
    with session_scope(harness.factory) as session:
        row = session.scalar(select(MailDomain).where(MailDomain.name == name))
        if row is not None:
            session.expunge(row)
        return row


async def add_domain_via_web(admin: Admin, name: str = "example.com"):  # noqa: ANN201
    token = await admin.harness.csrf_token(admin.browser)
    return await post(admin.browser, "/admin/domains", {"name": name}, token=token)


def spec_of(admin: Admin, name: str = "example.com", *, staged: bool = False) -> DomainSpec:
    """The spec the panel builds for ``name`` (to publish its records in the fake DNS)."""
    config = admin.harness.config
    with session_scope(admin.harness.factory) as session:
        row = domain_row(admin.harness, name)
        assert row is not None
        inputs = domains_model.load_inputs(session, row.id, config)
    assert inputs is not None
    spec = domains_model.build_spec(inputs, staged=staged)
    assert spec is not None
    return spec


def publish_all(dns: Dns, spec: DomainSpec) -> None:
    good_dns(spec, dns.fake)
    publish_key(dns, spec)


def publish_key(dns: Dns, spec: DomainSpec) -> None:
    """The spec's DKIM record, under the spec's own selector, in two strings as a long one is."""
    value = f"v=DKIM1; k=rsa; p={spec.dkim_public_key}"
    dns.fake.set(
        f"{spec.selector}._domainkey.{spec.name}", "TXT", answer_txt((value[:200], value[200:]))
    )


MatrixGetter = Callable[[str], Any]
