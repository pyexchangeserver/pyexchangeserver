"""The Domains panel (list, add, remove, the live DNS matrix, zone export, DKIM key
change). Hostile first: everything from DNS and from the form is untrusted text."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import select

from pyexchangeserver.adminops import dkim, notices
from pyexchangeserver.adminops.dnscheck import Answer, answer_txt
from pyexchangeserver.store import User, add_alias, session_scope
from pyexchangeserver.store.models import MailDomain
from pyexchangeserver.web.apps.admin import domains as domains_module

from ..harness import WebFactory
from ..helpers import assert_clean_markup
from .domains_support import (
    Dns,
    add_domain_via_web,
    domain_row,
    domains_admin,
    publish_all,
    spec_of,
)
from .support import Admin, audit_rows, open_window, post, session_id

SCRIPT = "<script>alert(1)</script>"


async def _csrf(admin: Admin) -> str:
    return await admin.harness.csrf_token(admin.browser)


async def _post(admin: Admin, path: str, **data: str):  # noqa: ANN202
    return await post(admin.browser, path, data, token=await _csrf(admin))


# -- hostile ----------------------------------------------------------------------------------


async def test_dns_text_is_never_markup(make_web: WebFactory, tmp_path: Path, dns: Dns) -> None:
    admin = await domains_admin(make_web, tmp_path)
    assert (await add_domain_via_web(admin)).status == 303
    spec = spec_of(admin)
    publish_all(dns, spec)
    # hostile answers where the checker quotes and shows what DNS said
    dns.fake.set("example.com", "TXT", answer_txt(f'v=spf1 "{SCRIPT}" ip4:{spec.ipv4} -all'))
    dns.fake.set("_dmarc.example.com", "TXT", answer_txt(f"v=DMARC1; p=none; rua={SCRIPT}"))
    dns.fake.set("default._domainkey.example.com", "TXT", answer_txt(f"v=DKIM1; k=rsa; p={SCRIPT}"))
    dns.fake.set(f"{spec.selector}._domainkey.example.com", "TXT", answer_txt(f"x {SCRIPT}"))
    response = await admin.browser.get("/admin/domains/1/matrix")
    body = await response.text()
    assert response.status == 200
    assert "<script>alert(1)" not in body and "&lt;script&gt;" in body
    assert_clean_markup(f"<div>{body}</div>")


async def test_a_hostile_domain_name_is_refused_and_shown_inert(
    make_web: WebFactory, tmp_path: Path
) -> None:
    admin = await domains_admin(make_web, tmp_path)
    response = await add_domain_via_web(admin, f'"{SCRIPT}.example.com')
    body = await response.text()
    assert response.status == 422
    assert "<script>alert(1)" not in body and "&lt;script&gt;" in body
    assert domain_row(admin.harness, SCRIPT) is None
    assert not [r for r in audit_rows(admin.harness) if r.action == "domain-add"]


@pytest.mark.parametrize(
    "name",
    [
        "",
        "   ",
        "nodot",
        "a..b.com",
        "-bad.example.com",
        "x" * 300 + ".com",
        "a b.com",
        "ex_ample.com/x",
    ],
)
async def test_add_refuses_what_is_not_a_domain(
    make_web: WebFactory, tmp_path: Path, name: str
) -> None:
    admin = await domains_admin(make_web, tmp_path)
    assert (await add_domain_via_web(admin, name)).status == 422
    assert not list((tmp_path / "dkim").iterdir())


async def test_the_dns_routes_take_only_a_stored_domain_id(
    make_web: WebFactory, tmp_path: Path, dns: Dns
) -> None:
    admin = await domains_admin(make_web, tmp_path)
    await add_domain_via_web(admin)
    spec = spec_of(admin)
    publish_all(dns, spec)
    for junk in ("999", "0", "1abc", "-1", "1e1", "%00", "１"):
        assert (await admin.browser.get(f"/admin/domains/{junk}/matrix")).status == 404
        assert (await admin.browser.get(f"/admin/domains/{junk}/zone")).status == 404
    # a name, resolver or server in the query string changes nothing
    dns.fake.calls.clear()
    response = await admin.browser.get(
        "/admin/domains/1/matrix?domain=evil.test&name=evil.test&resolver=127.0.0.1&server=10.0.0.1"
    )
    assert response.status == 200
    assert dns.fake.calls
    assert all("evil" not in call[1] for call in dns.fake.calls)
    assert {call[0] for call in dns.fake.calls} <= {
        "1.1.1.1",
        "8.8.8.8",
        "9.9.9.9",
        "192.0.2.53",
    }


async def test_a_non_admin_gets_the_404_everywhere(make_web: WebFactory, tmp_path: Path) -> None:
    admin = await domains_admin(make_web, tmp_path)
    await add_domain_via_web(admin)
    bob = admin.harness.add_user("bob@example.invalid")
    browser = admin.harness.browser(bob)
    token = await admin.harness.csrf_token(browser)
    for tail in ("", "/1", "/1/matrix", "/1/zone", "/1/rotation"):
        assert (await browser.get(f"/admin/domains{tail}")).status == 404
    for tail in ("", "/1/remove", "/1/dkim/make", "/1/dkim/stage", "/1/dkim/switch"):
        assert (await post(browser, f"/admin/domains{tail}", {}, token=token)).status == 404


@pytest.mark.parametrize(
    "tail", ["", "/1/remove", "/1/dkim/make", "/1/dkim/stage", "/1/dkim/cancel", "/1/dkim/switch"]
)
async def test_without_the_step_up_nothing_changes(
    make_web: WebFactory, tmp_path: Path, tail: str
) -> None:
    admin = await domains_admin(make_web, tmp_path, sudo=False)
    with session_scope(admin.harness.factory) as session:
        session.add(MailDomain(name="example.com"))
    before = len(audit_rows(admin.harness))
    response = await _post(
        admin, f"/admin/domains{tail}", name="new.example.org", confirm_name="example.com"
    )
    assert response.status == 303 and response.headers["Location"].startswith("/admin/confirm")
    assert len(audit_rows(admin.harness)) == before
    assert domain_row(admin.harness, "new.example.org") is None


# -- add, list, remove ------------------------------------------------------------------------


async def test_add_makes_the_row_and_key_audits_and_goes_live(
    make_web: WebFactory, tmp_path: Path
) -> None:
    admin = await domains_admin(make_web, tmp_path)
    registry = dkim.DkimRegistry(admin.harness.factory)
    dkim.ACTIVE = registry
    try:
        response = await add_domain_via_web(admin, "  Example.COM. ")
        assert response.status == 303
        assert response.headers["Location"].endswith("/admin/domains/1?notice=domain-added")
        row = domain_row(admin.harness, "example.com")
        assert row is not None and row.selector == "mail" and row.key_path
        assert Path(row.key_path).parent == tmp_path / "dkim" and Path(row.key_path).exists()
        assert registry.identities == ("example.com/mail",)  # hot: no restart
    finally:
        dkim.ACTIVE = None
    rows = [r for r in audit_rows(admin.harness) if r.action == "domain-add"]
    assert [(r.target, r.actor) for r in rows] == [("example.com", admin.user.address)]
    # the same name again is refused, and makes no second key
    again = await add_domain_via_web(admin, "example.com")
    assert again.status == 422 and "already" in await again.text()
    assert len(list((tmp_path / "dkim").iterdir())) == 1  # no second key


async def test_the_list_says_where_each_domain_stands(
    make_web: WebFactory, tmp_path: Path, dns: Dns
) -> None:
    admin = await domains_admin(make_web, tmp_path)
    await add_domain_via_web(admin)
    text = await (await admin.browser.get("/admin/domains")).text()
    assert "example.com" in text and "not checked yet" in text
    publish_all(dns, spec_of(admin))
    await admin.browser.get("/admin/domains/1/matrix")
    text = await (await admin.browser.get("/admin/domains")).text()
    assert "DNS is all correct" in text


async def test_remove_is_refused_while_an_address_uses_the_domain(
    make_web: WebFactory, tmp_path: Path
) -> None:
    admin = await domains_admin(make_web, tmp_path)
    await add_domain_via_web(admin, "other.example.org")
    bob = admin.harness.add_user("bob@other.example.org")
    row = domain_row(admin.harness, "other.example.org")
    assert row is not None
    refused = await _post(
        admin, f"/admin/domains/{row.id}/remove", confirm_name="other.example.org"
    )
    assert refused.status == 422 and "still use" in await refused.text()
    # an alias counts too
    with session_scope(admin.harness.factory) as session:
        owner = session.scalar(select(User).where(User.id == bob.user_id))
        assert owner is not None
        add_alias(session, owner, "al@other.example.org")
        owner.primary_address = "bob@example.invalid"
    refused = await _post(
        admin, f"/admin/domains/{row.id}/remove", confirm_name="other.example.org"
    )
    assert refused.status == 422
    assert domain_row(admin.harness, "other.example.org") is not None
    assert Path(row.key_path).exists()
    assert not [r for r in audit_rows(admin.harness) if r.action == "domain-remove"]


async def test_remove_needs_the_typed_name_and_then_removes_audits_and_tells(
    make_web: WebFactory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[notices.Notice] = []
    monkeypatch.setattr(notices, "NTFY_HOOK", sent.append)
    admin = await domains_admin(make_web, tmp_path)
    await add_domain_via_web(admin, "other.example.org")
    row = domain_row(admin.harness, "other.example.org")
    assert row is not None
    wrong = await _post(admin, f"/admin/domains/{row.id}/remove", confirm_name="other.example.com")
    assert wrong.status == 422 and domain_row(admin.harness, "other.example.org") is not None
    ok = await _post(admin, f"/admin/domains/{row.id}/remove", confirm_name="OTHER.example.org.")
    assert ok.status == 303 and ok.headers["Location"].endswith("?notice=domain-removed")
    assert domain_row(admin.harness, "other.example.org") is None
    assert not Path(row.key_path).exists()
    assert [r.target for r in audit_rows(admin.harness) if r.action == "domain-remove"] == [
        "other.example.org"
    ]
    assert [n.kind for n in sent if n.kind.startswith("domain")] == [
        "domain-added",
        "domain-removed",
    ]


async def test_the_main_domain_cannot_be_removed(make_web: WebFactory, tmp_path: Path) -> None:
    admin = await domains_admin(make_web, tmp_path)
    await add_domain_via_web(admin)
    with session_scope(admin.harness.factory) as session:
        row = session.scalar(select(MailDomain).where(MailDomain.name == "example.com"))
        assert row is not None
        row.is_primary = True
    response = await _post(admin, "/admin/domains/1/remove", confirm_name="example.com")
    assert response.status == 422 and domain_row(admin.harness, "example.com") is not None


# -- the live matrix, the export --------------------------------------------------------------


async def test_the_matrix_polls_while_anything_is_wrong_and_stops_when_all_is_right(
    make_web: WebFactory, tmp_path: Path, dns: Dns
) -> None:
    admin = await domains_admin(make_web, tmp_path)
    await add_domain_via_web(admin)
    page = await (await admin.browser.get("/admin/domains/1")).text()
    assert 'hx-get="/admin/domains/1/matrix"' in page and 'hx-trigger="load"' in page
    assert "data-copy" not in page  # the cards come with the first poll
    wrong = await (await admin.browser.get("/admin/domains/1/matrix")).text()
    assert 'hx-trigger="every 5s"' in wrong and "Not there yet" in wrong
    assert "Add this record" in wrong  # what to do next, in words
    publish_all(dns, spec_of(admin))
    right = await (await admin.browser.get("/admin/domains/1/matrix")).text()
    assert "hx-get" not in right and "every" not in right.split("dns-summary")[0]
    assert "data-copy" in right and "/admin/domains/1/zone" in right


async def test_mx_waits_until_inbound_is_ready(
    make_web: WebFactory, tmp_path: Path, dns: Dns
) -> None:
    admin = await domains_admin(make_web, tmp_path, inbound_auth_enabled=False)
    await add_domain_via_web(admin)
    publish_all(dns, spec_of(admin))
    dns.fake.set("example.com", "MX", Answer("nodata"))
    body = await (await admin.browser.get("/admin/domains/1/matrix")).text()
    assert "Publish this last" in body
    assert body.index('data-record="mx"') > body.index('data-record="spf"')


async def test_the_zone_export_is_the_expected_records(
    make_web: WebFactory, tmp_path: Path
) -> None:
    admin = await domains_admin(make_web, tmp_path)
    await add_domain_via_web(admin)
    response = await admin.browser.get("/admin/domains/1/zone")
    body = await response.text()
    assert response.status == 200
    assert response.headers["Content-Disposition"] == 'attachment; filename="example.com.zone.txt"'
    assert response.headers["Content-Type"].startswith("text/plain")
    assert "$ORIGIN example.com." in body and "_domainkey.example.com." in body and "MX" in body


async def test_polling_is_rate_limited_per_session(
    make_web: WebFactory, tmp_path: Path, dns: Dns, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(domains_module, "POLL_LIMIT", 3)
    admin = await domains_admin(make_web, tmp_path)
    await add_domain_via_web(admin)
    statuses = [(await admin.browser.get("/admin/domains/1/matrix")).status for _ in range(5)]
    assert statuses == [200, 200, 200, 429, 429]
    assert (await admin.browser.get("/admin/domains/1/matrix")).headers["Retry-After"]
    # another session has its own budget
    other = admin.harness.browser(admin.user)
    open_window(admin.harness, session_id(admin.harness, admin.user, nth=1))
    assert (await other.get("/admin/domains/1/matrix")).status == 200


# -- DKIM key change --------------------------------------------------------------------------


async def test_the_key_change_waits_for_the_checks_and_then_switches(
    make_web: WebFactory, tmp_path: Path, dns: Dns
) -> None:
    admin = await domains_admin(make_web, tmp_path)
    await add_domain_via_web(admin)
    publish_all(dns, spec_of(admin))
    registry = dkim.DkimRegistry(admin.harness.factory)
    dkim.ACTIVE = registry
    try:
        staged = await _post(admin, "/admin/domains/1/dkim/stage", selector="k2")
        assert staged.status == 303 and staged.headers["Location"].endswith("notice=dkim-staged")
        row = domain_row(admin.harness, "example.com")
        assert row is not None and row.selector == "mail" and row.next_selector == "k2"
        # a second change while one is staged is refused
        assert (await _post(admin, "/admin/domains/1/dkim/stage", selector="k3")).status == 422
        # not published: the card polls, the switch is off, and a forced switch is refused
        card = await (await admin.browser.get("/admin/domains/1/rotation")).text()
        assert 'hx-trigger="every 5s"' in card and "disabled" in card
        refused = await _post(admin, "/admin/domains/1/dkim/switch")
        assert refused.status == 422 and "does not show everywhere" in await refused.text()
        row = domain_row(admin.harness, "example.com")
        assert row is not None and row.selector == "mail"
        # published at the authoritative server only: still not enough (public ones lag)
        new_spec = spec_of(admin, staged=True)
        name = "k2._domainkey.example.com"
        value = f"v=DKIM1; k=rsa; p={new_spec.dkim_public_key}"
        dns.fake.set(name, "TXT", answer_txt((value[:200], value[200:])))
        for server in ("1.1.1.1", "8.8.8.8", "9.9.9.9"):
            dns.fake.set_on(server, name, "TXT", None)
        assert (await _post(admin, "/admin/domains/1/dkim/switch")).status == 422
        # now everywhere
        for server in ("1.1.1.1", "8.8.8.8", "9.9.9.9"):
            dns.fake.per_server.pop((server, name, "TXT"))
        card = await (await admin.browser.get("/admin/domains/1/rotation")).text()
        assert "hx-get" not in card and "You can switch now" in card
        done = await _post(admin, "/admin/domains/1/dkim/switch")
        assert done.status == 303 and done.headers["Location"].endswith("notice=dkim-switched")
        row = domain_row(admin.harness, "example.com")
        assert row is not None and row.selector == "k2" and row.next_selector == ""
        assert registry.identities == ("example.com/k2",)  # signing follows, with no restart
    finally:
        dkim.ACTIVE = None
    actions = [r.action for r in audit_rows(admin.harness)]
    assert "dkim-rotation-staged" in actions and "dkim-rotation-switched" in actions


async def test_a_key_change_can_be_given_up(make_web: WebFactory, tmp_path: Path, dns: Dns) -> None:
    admin = await domains_admin(make_web, tmp_path)
    await add_domain_via_web(admin)
    await _post(admin, "/admin/domains/1/dkim/stage", selector="k2")
    before = domain_row(admin.harness, "example.com")
    assert before is not None and Path(before.next_key_path).exists()
    done = await _post(admin, "/admin/domains/1/dkim/cancel")
    assert done.status == 303
    row = domain_row(admin.harness, "example.com")
    assert row is not None and row.next_selector == "" and row.selector == "mail"
    assert not Path(before.next_key_path).exists() and Path(row.key_path).exists()


@pytest.mark.parametrize("selector", ["", "mail", "bad selector", "../x", SCRIPT, "a" * 80])
async def test_a_bad_new_key_name_is_refused(
    make_web: WebFactory, tmp_path: Path, selector: str
) -> None:
    admin = await domains_admin(make_web, tmp_path)
    await add_domain_via_web(admin)
    response = await _post(admin, "/admin/domains/1/dkim/stage", selector=selector)
    body = await response.text()
    assert response.status == 422 and "<script>alert(1)" not in body
    row = domain_row(admin.harness, "example.com")
    assert row is not None and row.next_selector == ""


async def test_a_domain_without_a_key_offers_to_make_one(
    make_web: WebFactory, tmp_path: Path
) -> None:
    admin = await domains_admin(make_web, tmp_path)
    with session_scope(admin.harness.factory) as session:
        session.add(MailDomain(name="example.com"))
    page = await (await admin.browser.get("/admin/domains/1")).text()
    assert "no signing key yet" in page and "dns-matrix" not in page
    assert (await admin.browser.get("/admin/domains/1/zone")).status == 404
    done = await _post(admin, "/admin/domains/1/dkim/make")
    assert done.status == 303, (done.headers, await done.text())
    row = domain_row(admin.harness, "example.com")
    assert row is not None and row.selector == "mail" and Path(row.key_path).exists()
    assert (await _post(admin, "/admin/domains/1/dkim/make")).status == 422  # already has one
