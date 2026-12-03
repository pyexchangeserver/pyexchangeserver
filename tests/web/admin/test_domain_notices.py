"""The admins are told of a new domain and of a signing-key switch."""

from __future__ import annotations

from pathlib import Path

import pytest

from pyexchangeserver.adminops import notices
from pyexchangeserver.adminops.audit import Actor
from pyexchangeserver.store import session_scope
from pyexchangeserver.web.apps.admin import domains_model

from ..harness import WebFactory
from .domains_support import Dns, add_domain_via_web, domains_admin
from .test_domains_panel import _post


async def test_adding_a_domain_and_switching_the_key_tell_the_admins(
    make_web: WebFactory, tmp_path: Path, dns: Dns, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[notices.Notice] = []
    monkeypatch.setattr(notices, "NTFY_HOOK", sent.append)
    admin = await domains_admin(make_web, tmp_path)
    await add_domain_via_web(admin)
    added = [n for n in sent if n.kind == "domain-added"]
    assert len(added) == 1 and "example.com" in added[0].subject
    assert admin.user.address in added[0].body
    assert (await _post(admin, "/admin/domains/1/dkim/stage", selector="k2")).status == 303
    with session_scope(admin.harness.factory) as session:
        out = domains_model.switch_rotation(session, 1, actor=Actor(address=admin.user.address))
    assert out.ok, out.message
    switched = [n for n in sent if n.kind == "dkim-switched"]
    assert len(switched) == 1 and "k2" in switched[0].body
