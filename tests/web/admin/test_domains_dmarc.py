"""DMARC reports on the domain page, through ``dmarc_reports`` (the data of
``pyexchange-admin dmarc-report``). Hostile first: a report is XML a stranger wrote."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from xml.sax.saxutils import escape

import pytest
from sqlalchemy import select

from pyexchangeserver.adminops import dmarcpanel as dr
from pyexchangeserver.delivery import deliver
from pyexchangeserver.store import User, session_scope, user_by_address
from smtp.test_dmarc_reports import Rec, as_zip, mime, xml_report

from ..harness import WebFactory
from ..helpers import assert_clean_markup
from .domains_support import add_domain_via_web, domains_admin
from .support import Admin, audit_rows, post

SCRIPT = "<script>alert(1)</script>"
NOW = datetime.now(UTC)


@pytest.fixture(autouse=True)
def names(monkeypatch: pytest.MonkeyPatch) -> None:
    """No report reading ever asks the network for a name."""
    monkeypatch.setattr(dr, "reverse_name", lambda ip: f"host-{ip.replace('.', '-')}.test")


async def _ready(make_web: WebFactory, tmp_path: Path, **kw) -> Admin:  # noqa: ANN003
    admin = await domains_admin(make_web, tmp_path, **kw)
    await add_domain_via_web(admin)
    return admin


async def _post(admin: Admin, path: str, **data: str):  # noqa: ANN202
    return await post(
        admin.browser, path, data, token=await admin.harness.csrf_token(admin.browser)
    )


async def _with_mailbox(make_web: WebFactory, tmp_path: Path, **kw) -> Admin:  # noqa: ANN003
    admin = await _ready(make_web, tmp_path, **kw)
    assert (await _post(admin, "/admin/domains/1/dmarc/create")).status == 303
    return admin


def _deliver(admin: Admin, raw: bytes, address: str = "dmarc-reports@example.com") -> None:
    with session_scope(admin.harness.factory) as session:
        user = user_by_address(session, address)
        assert user is not None and user.mailbox is not None
        deliver(session, user.mailbox, raw, hooks=False)


def _report(report_id: str, records: list[Rec], **kw) -> bytes:  # noqa: ANN003
    kw.setdefault("domain", "example.com")
    kw.setdefault("end", NOW - timedelta(hours=6))
    return mime(as_zip(xml_report(report_id=report_id, records=records, **kw)))


OURS = "203.0.113.10"
BAD = "198.51.100.7"


# -- hostile ----------------------------------------------------------------------------------


async def test_every_text_of_a_report_is_inert(make_web: WebFactory, tmp_path: Path) -> None:
    admin = await _with_mailbox(make_web, tmp_path)
    hostile = escape(SCRIPT)  # (the XML parser turns it back into the literal text)
    _deliver(
        admin,
        _report(
            "9",
            [
                Rec(
                    ip=BAD,
                    count=4,
                    dkim="fail",
                    spf="fail",
                    header_from=hostile,
                    envelope_from=hostile,
                    dkim_results=((hostile, "fail", hostile),),
                    spf_results=((hostile, "fail", "mfrom"),),
                    reasons=((hostile, hostile),),
                )
            ],
            org=hostile,
            policy=f"<p>{hostile}</p>",
        ),
    )
    card = await (await admin.browser.get("/admin/domains/1/dmarc")).text()
    text = await (await admin.browser.get("/admin/domains/1/dmarc.txt")).text()
    assert "<script>alert(1)" not in card and "&lt;script&gt;" in card
    assert BAD in card and "failed DMARC" in card  # the card still says what matters
    assert_clean_markup(f"<div>{card}</div>")
    assert "<script" in text  # (the plain-text download is data, served as text/plain below)
    response = await admin.browser.get("/admin/domains/1/dmarc.txt")
    assert response.headers["Content-Type"].startswith("text/plain")
    assert response.headers["X-Content-Type-Options"] == "nosniff"


async def test_a_hostile_name_for_a_source_is_inert(
    make_web: WebFactory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dr, "reverse_name", lambda ip: SCRIPT)
    admin = await _with_mailbox(make_web, tmp_path)
    _deliver(admin, _report("1", [Rec(ip=BAD, count=2, dkim="fail", spf="fail")]))
    card = await (await admin.browser.get("/admin/domains/1/dmarc")).text()
    assert "<script>alert(1)" not in card and "&lt;script&gt;" in card


async def test_the_report_routes_are_closed_to_a_non_admin(
    make_web: WebFactory, tmp_path: Path
) -> None:
    admin = await _with_mailbox(make_web, tmp_path)
    bob = admin.harness.add_user("bob@example.invalid")
    browser = admin.harness.browser(bob)
    token = await admin.harness.csrf_token(browser)
    for path in ("/admin/domains/1/dmarc", "/admin/domains/1/dmarc.txt"):
        assert (await browser.get(path)).status == 404
    assert (await post(browser, "/admin/domains/1/dmarc/create", {}, token=token)).status == 404


async def test_a_source_list_is_cut(make_web: WebFactory, tmp_path: Path) -> None:
    admin = await _with_mailbox(make_web, tmp_path)
    records = [Rec(ip=f"198.51.100.{n}", count=1, dkim="fail", spf="fail") for n in range(1, 61)]
    _deliver(admin, _report("big", records))
    card = await (await admin.browser.get("/admin/domains/1/dmarc")).text()
    assert card.count("<tr>") <= 21 + 1 and "The 20 biggest are shown" in card


# -- the mailbox ------------------------------------------------------------------------------


async def test_without_a_report_mailbox_the_card_says_how_to_make_one(
    make_web: WebFactory, tmp_path: Path
) -> None:
    admin = await _ready(make_web, tmp_path)
    card = await (await admin.browser.get("/admin/domains/1/dmarc")).text()
    assert "dmarc-reports@example.com" in card
    assert "pyexchange-admin add-user dmarc-reports@example.com --no-login" in card
    assert "rua=mailto:dmarc-reports@example.com" in card and "data-copy=" in card
    assert 'action="/admin/domains/1/dmarc/create"' in card
    page = await (await admin.browser.get("/admin/domains/1")).text()
    assert 'hx-get="/admin/domains/1/dmarc?days=7"' in page  # the page loads the card by htmx


async def test_the_button_makes_the_mailbox_audits_and_needs_the_step_up(
    make_web: WebFactory, tmp_path: Path
) -> None:
    sudo_less = await _ready(make_web, tmp_path, sudo=False)
    response = await _post(sudo_less, "/admin/domains/1/dmarc/create")
    assert response.status == 303 and response.headers["Location"].startswith("/admin/confirm")
    with session_scope(sudo_less.harness.factory) as session:
        assert user_by_address(session, "dmarc-reports@example.com") is None


async def test_the_button_makes_a_receive_only_mailbox(
    make_web: WebFactory, tmp_path: Path
) -> None:
    admin = await _ready(make_web, tmp_path)
    response = await _post(admin, "/admin/domains/1/dmarc/create")
    assert response.status == 303 and response.headers["Location"].endswith("notice=dmarc-created")
    with session_scope(admin.harness.factory) as session:
        user = session.scalar(
            select(User).where(User.primary_address == "dmarc-reports@example.com")
        )
        assert user is not None and user.mailbox is not None
        assert not user.is_admin
    assert [
        (r.action, r.target) for r in audit_rows(admin.harness) if r.action == "user-create"
    ] == [("user-create", "dmarc-reports@example.com")]
    # a second press is refused and changes nothing
    again = await _post(admin, "/admin/domains/1/dmarc/create")
    assert again.status == 422 and "already in use" in await again.text()
    card = await (await admin.browser.get("/admin/domains/1/dmarc")).text()
    assert "No reports in this period yet" in card  # the mailbox exists now: an empty report


async def test_the_mailbox_the_command_line_would_use_is_used(
    make_web: WebFactory, tmp_path: Path
) -> None:
    admin = await _ready(make_web, tmp_path, dmarc_report_address="reports@example.invalid")
    admin.harness.add_user("reports@example.invalid")
    _deliver(admin, _report("c", [Rec(ip=OURS, count=5)]), address="reports@example.invalid")
    card = await (await admin.browser.get("/admin/domains/1/dmarc")).text()
    assert "reports@example.invalid" in card and "1 report(s)" in card


# -- the summary ------------------------------------------------------------------------------


async def test_the_card_summarises_this_domains_reports_in_words(
    make_web: WebFactory, tmp_path: Path
) -> None:
    admin = await _with_mailbox(make_web, tmp_path)
    _deliver(
        admin,
        _report("1", [Rec(ip=OURS, count=8), Rec(ip=BAD, count=2, dkim="fail", spf="fail")]),
    )
    # another domain's report in the same mailbox is not this domain's
    _deliver(admin, _report("2", [Rec(ip="192.0.2.99", count=50)], domain="other.test"))
    card = await (await admin.browser.get("/admin/domains/1/dmarc")).text()
    assert "1 report(s) from 1 organisation(s), 10 message(s)" in card
    assert "80% passed DMARC" in card
    assert "Some mail claiming to be from this domain failed DMARC" in card
    assert BAD in card and "host-198-51-100-7.test" in card
    assert "192.0.2.99" not in card and "other.test" not in card
    assert "monitoring only" in card  # p=none, in words
    assert "dmarc.txt?days=7" in card


async def test_the_days_choice_is_limited_and_changes_what_is_counted(
    make_web: WebFactory, tmp_path: Path
) -> None:
    admin = await _with_mailbox(make_web, tmp_path)
    _deliver(admin, _report("old", [Rec(ip=OURS, count=3)], end=NOW - timedelta(days=20)))
    week = await (await admin.browser.get("/admin/domains/1/dmarc?days=7")).text()
    month = await (await admin.browser.get("/admin/domains/1/dmarc?days=30")).text()
    junk = await (await admin.browser.get("/admin/domains/1/dmarc?days=100000")).text()
    assert "0 report(s)" in week and "1 report(s)" in month
    assert "0 report(s)" in junk and "the last 7 days" in junk


async def test_the_text_download_is_what_the_command_line_prints(
    make_web: WebFactory, tmp_path: Path
) -> None:
    admin = await _with_mailbox(make_web, tmp_path)
    _deliver(
        admin, _report("1", [Rec(ip=OURS, count=8), Rec(ip=BAD, count=2, dkim="fail", spf="fail")])
    )
    response = await admin.browser.get("/admin/domains/1/dmarc.txt?days=7")
    body = await response.text()
    assert response.status == 200
    assert response.headers["Content-Disposition"] == 'attachment; filename="example.com.dmarc.txt"'
    assert body.startswith("DMARC aggregate reports for example.com")
    assert "ATTENTION" in body and BAD in body


async def test_report_reads_are_rate_limited(
    make_web: WebFactory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyexchangeserver.web.apps.admin import domains_dmarc

    monkeypatch.setattr(domains_dmarc, "READ_LIMIT", 2)
    admin = await _with_mailbox(make_web, tmp_path)
    statuses = [(await admin.browser.get("/admin/domains/1/dmarc")).status for _ in range(4)]
    assert statuses == [200, 200, 429, 429]
    assert (await admin.browser.get("/admin/domains/1/matrix")).status == 200  # its own budget
