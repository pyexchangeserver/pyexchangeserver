"""The mail tests on the domain page (inbound probe, outbound test, port-25 preflight).
Hostile first: a probe's result and a queue row's text are untrusted."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from pyexchangeserver.adminops import mailtest, probes
from pyexchangeserver.smtp.inbound import probe_verdicts
from pyexchangeserver.store import session_scope
from pyexchangeserver.store.models import MailDomain, MailProbe, OutboundMessage, OutboundState

from ..harness import WebFactory
from ..helpers import assert_clean_markup
from .domains_support import add_domain_via_web, domains_admin
from .support import Admin, audit_rows, post

SCRIPT = "<script>alert(1)</script>"


async def _post(admin: Admin, path: str, **data: str):  # noqa: ANN202
    return await post(
        admin.browser, path, data, token=await admin.harness.csrf_token(admin.browser)
    )


async def _ready(make_web: WebFactory, tmp_path: Path, **kw) -> Admin:  # noqa: ANN003
    admin = await domains_admin(make_web, tmp_path, **kw)
    await add_domain_via_web(admin)
    return admin


def _probe_row(admin: Admin) -> MailProbe | None:
    with session_scope(admin.harness.factory) as session:
        row = session.scalar(select(MailProbe).order_by(MailProbe.id.desc()))
        if row is not None:
            session.expunge(row)
        return row


def _arrive(admin: Admin, result: dict[str, object]) -> None:
    with session_scope(admin.harness.factory) as session:
        row = session.scalar(select(MailProbe))
        assert row is not None
        assert probes.record_result(session, row.id, result)  # type: ignore[arg-type]


# -- hostile ----------------------------------------------------------------------------------


async def test_a_hostile_probe_result_is_inert(make_web: WebFactory, tmp_path: Path) -> None:
    admin = await _ready(make_web, tmp_path)
    await _post(admin, "/admin/domains/1/probe")
    _arrive(
        admin,
        {
            "received_at": SCRIPT,
            "source_ip": f"1.2.3.4{SCRIPT}",
            "tls": SCRIPT,
            "spf": SCRIPT,
            "dkim": f"pass{SCRIPT}",
            "dmarc": "x" * 5000,
        },
    )
    page = await (await admin.browser.get("/admin/domains/1")).text()
    card = await (await admin.browser.get("/admin/domains/1/probe")).text()
    for body in (page, card):
        assert "<script>alert(1)" not in body
        assert "1.2.3.4" not in body  # not an IP address: not shown
        assert "x" * 200 not in body  # cut
    assert "&lt;script&gt;" in card  # the unknown word is shown, escaped
    assert_clean_markup(f"<div>{card}</div>")


async def test_a_hostile_header_in_the_test_mail_cannot_reach_the_page(
    make_web: WebFactory, tmp_path: Path
) -> None:
    """What the SMTP side records is the three words of the Authentication-Results header; text
    around them is dropped there, and what is left is escaped here."""
    admin = await _ready(make_web, tmp_path)
    await _post(admin, "/admin/domains/1/probe")
    stamped = (
        f"Authentication-Results: mx.test; spf=pass{SCRIPT} smtp.mailfrom=a@b; "
        f"dkim=fail header.d={SCRIPT}; dmarc=none\r\nSubject: {SCRIPT}\r\n\r\nbody"
    ).encode()
    verdicts = probe_verdicts(stamped)
    _arrive(
        admin,
        {
            "received_at": datetime.now(UTC).isoformat(),
            "source_ip": "192.0.2.9",
            "tls": True,
            **verdicts,
        },
    )
    card = await (await admin.browser.get("/admin/domains/1/probe")).text()
    assert "<script" not in card and "alert(1)" not in card
    assert "192.0.2.9" in card and "Passed" in card and "Failed" in card


@pytest.mark.parametrize(
    "address",
    [
        "",
        "nobody",
        "a@b",
        "a@b.com\r\nBcc: x@y.com",
        "a@b.com\nBcc: x@y.com",
        "a@b.com, c@d.com",
        "A Name <a@b.com>",
        f"{SCRIPT}@b.com",
        "a@b.com>",
        "a" * 300 + "@b.com",
        "a@" + "b" * 70 + ".com",
        "a b@c.com",
    ],
)
async def test_the_outbound_test_validates_the_address(
    make_web: WebFactory, tmp_path: Path, address: str
) -> None:
    admin = await _ready(make_web, tmp_path)
    response = await _post(admin, "/admin/domains/1/send-test", to=address, sender="postmaster")
    body = await response.text()
    assert response.status == 422 and "<script>alert(1)" not in body
    with session_scope(admin.harness.factory) as session:
        assert session.scalar(select(OutboundMessage.id)) is None
    assert not [r for r in audit_rows(admin.harness) if r.action == "domain-test-send"]


async def test_a_hostile_failure_text_from_the_queue_is_inert(
    make_web: WebFactory, tmp_path: Path
) -> None:
    admin = await _ready(make_web, tmp_path)
    queued = await _post(
        admin, "/admin/domains/1/send-test", to="you@elsewhere.test", sender="postmaster"
    )
    row_id = int(queued.headers["Location"].split("test=")[1].split("#")[0])
    with session_scope(admin.harness.factory) as session:
        row = session.get(OutboundMessage, row_id)
        assert row is not None
        row.state = OutboundState.FAILED
        row.recipient_status = json.dumps(
            {
                "you@elsewhere.test": {
                    "state": "failed",
                    "code": 550,
                    "diag": f"no {SCRIPT}\x00\x1b[31m",
                }
            }
        )
    body = await (await admin.browser.get(f"/admin/domains/1/send-test/{row_id}")).text()
    assert "<script>alert(1)" not in body and "\x1b" not in body and "\x00" not in body
    assert "Failed" in body and "&lt;script&gt;" in body and "hx-get" not in body


async def test_the_mail_test_routes_are_closed_to_a_non_admin(
    make_web: WebFactory, tmp_path: Path
) -> None:
    admin = await _ready(make_web, tmp_path)
    bob = admin.harness.add_user("bob@example.invalid")
    browser = admin.harness.browser(bob)
    token = await admin.harness.csrf_token(browser)
    for path in ("/admin/domains/1/probe", "/admin/domains/1/send-test/1"):
        assert (await browser.get(path)).status == 404
    for path in ("/probe", "/send-test", "/preflight"):
        assert (
            await post(browser, f"/admin/domains/1{path}", {"to": "a@b.com"}, token=token)
        ).status == 404


async def test_the_outbound_test_needs_the_step_up(make_web: WebFactory, tmp_path: Path) -> None:
    admin = await domains_admin(make_web, tmp_path, sudo=False)
    with session_scope(admin.harness.factory) as session:
        session.add(MailDomain(name="example.com"))
    response = await _post(
        admin, "/admin/domains/1/send-test", to="you@elsewhere.test", sender="postmaster"
    )
    assert response.status == 303 and response.headers["Location"].startswith("/admin/confirm")
    with session_scope(admin.harness.factory) as session:
        assert session.scalar(select(OutboundMessage.id)) is None


# -- the inbound probe ------------------------------------------------------------------------


async def test_a_probe_opens_shows_its_address_and_updates_when_the_mail_arrives(
    make_web: WebFactory, tmp_path: Path
) -> None:
    admin = await _ready(make_web, tmp_path)
    page = await (await admin.browser.get("/admin/domains/1")).text()
    assert "Open a test address" in page and "@example.com" not in page.split("probe-card")[1][:300]
    response = await _post(admin, "/admin/domains/1/probe")
    assert response.status == 303
    row = _probe_row(admin)
    assert (
        row is not None
        and row.address.startswith("probe-")
        and row.address.endswith("@example.com")
    )
    assert row.created_by == admin.user.address
    card = await (await admin.browser.get("/admin/domains/1/probe")).text()
    assert row.address in card and f'data-copy="{row.address}"' in card
    assert 'hx-trigger="every 5s"' in card  # live while it waits
    # a second click opens no second probe
    await _post(admin, "/admin/domains/1/probe")
    with session_scope(admin.harness.factory) as session:
        assert len(session.scalars(select(MailProbe)).all()) == 1
    # it arrives
    _arrive(
        admin,
        {
            "received_at": datetime.now(UTC).isoformat(),
            "source_ip": "209.85.220.41",
            "tls": True,
            "spf": "pass",
            "dkim": "pass",
            "dmarc": "fail",
        },
    )
    done = await (await admin.browser.get("/admin/domains/1/probe")).text()
    assert "hx-get" not in done  # stops polling
    assert "209.85.220.41" in done and "Encrypted" in done
    assert done.count("Passed") == 2 and "Failed" in done and "Neither SPF nor DKIM" in done
    assert row.address not in done  # the address is spent


async def test_an_expired_probe_says_so_and_expired_ones_are_purged_at_open(
    make_web: WebFactory, tmp_path: Path
) -> None:
    admin = await _ready(make_web, tmp_path)
    old = datetime.now(UTC) - timedelta(hours=3)
    with session_scope(admin.harness.factory) as session:
        session.add(
            MailProbe(
                domain_id=1,
                address="probe-old@example.com",
                created_at=old,
                expires_at=old + timedelta(minutes=30),
            )
        )
    card = await (await admin.browser.get("/admin/domains/1/probe")).text()
    assert "expired" in card and "hx-get" not in card
    await _post(admin, "/admin/domains/1/probe")
    with session_scope(admin.harness.factory) as session:
        addresses = [p.address for p in session.scalars(select(MailProbe))]
    assert len(addresses) == 1 and addresses[0] != "probe-old@example.com"


# -- the outbound test ------------------------------------------------------------------------


async def test_the_outbound_test_queues_one_message_audits_and_is_followed_to_delivered(
    make_web: WebFactory, tmp_path: Path
) -> None:
    admin = await _ready(make_web, tmp_path)
    response = await _post(
        admin, "/admin/domains/1/send-test", to=" you@elsewhere.test ", sender="postmaster"
    )
    assert response.status == 303
    row_id = int(response.headers["Location"].split("test=")[1].split("#")[0])
    with session_scope(admin.harness.factory) as session:
        row = session.get(OutboundMessage, row_id)
        assert row is not None
        assert json.loads(row.envelope_to) == ["you@elsewhere.test"]
        assert row.envelope_from == "postmaster@example.com"
        assert row.state == OutboundState.QUEUED and row.mailbox_id is not None
        raw = row.mime_blob
        assert (row.internet_message_id or "").startswith("<pyx-test-")
    assert b"From: postmaster@example.com" in raw and b"To: you@elsewhere.test" in raw
    assert b"Auto-Submitted: auto-generated" in raw
    rows = [r for r in audit_rows(admin.harness) if r.action == "domain-test-send"]
    assert [(r.target, r.actor) for r in rows] == [("example.com", admin.user.address)]
    page = await (await admin.browser.get(f"/admin/domains/1?test={row_id}")).text()
    assert f'hx-get="/admin/domains/1/send-test/{row_id}"' in page and "Waiting to be sent" in page
    with session_scope(admin.harness.factory) as session:
        row = session.get(OutboundMessage, row_id)
        assert row is not None
        row.state = OutboundState.SENT
    done = await (await admin.browser.get(f"/admin/domains/1/send-test/{row_id}")).text()
    assert "Delivered" in done and "hx-get" not in done


async def test_five_tests_an_hour(make_web: WebFactory, tmp_path: Path) -> None:
    admin = await _ready(make_web, tmp_path)
    for n in range(5):
        r = await _post(
            admin, "/admin/domains/1/send-test", to=f"u{n}@elsewhere.test", sender="postmaster"
        )
        assert r.status == 303
    sixth = await _post(
        admin, "/admin/domains/1/send-test", to="u6@elsewhere.test", sender="postmaster"
    )
    assert sixth.status == 422 and "Only 5 test messages an hour" in await sixth.text()
    with session_scope(admin.harness.factory) as session:
        assert len(session.scalars(select(OutboundMessage)).all()) == 5
    # an hour later the count has moved on
    with session_scope(admin.harness.factory) as session:
        assert mailtest.sent_in_window(session, admin.user.user_id) == 5
        later = datetime.now(UTC) + timedelta(minutes=61)
        assert mailtest.sent_in_window(session, admin.user.user_id, now=later) == 0


async def test_the_sender_is_the_domains_postmaster_or_the_admins_own_address(
    make_web: WebFactory, tmp_path: Path
) -> None:
    admin = await _ready(make_web, tmp_path)
    # the admin's own address is in example.invalid: not this domain's, so "me" is not on offer
    page = await (await admin.browser.get("/admin/domains/1")).text()
    assert (
        "postmaster@example.com" in page
        and admin.user.address not in page.split("Send it from")[1][:400]
    )
    refused = await _post(admin, "/admin/domains/1/send-test", to="a@elsewhere.test", sender="me")
    assert refused.status == 422
    odd = await _post(
        admin, "/admin/domains/1/send-test", to="a@elsewhere.test", sender="ceo@example.com"
    )
    assert odd.status == 422
    with session_scope(admin.harness.factory) as session:
        assert session.scalar(select(OutboundMessage.id)) is None


async def test_only_a_test_of_this_domain_can_be_followed(
    make_web: WebFactory, tmp_path: Path
) -> None:
    admin = await _ready(make_web, tmp_path)
    with session_scope(admin.harness.factory) as session:
        session.add(
            OutboundMessage(
                envelope_from="x@example.com",
                envelope_to=json.dumps(["y@elsewhere.test"]),
                mime_blob=b"Subject: a real message\r\n\r\nsecret",
                internet_message_id="<real@example.com>",
            )
        )
        session.add(
            OutboundMessage(
                envelope_from="x@other.test",
                envelope_to=json.dumps(["y@elsewhere.test"]),
                mime_blob=b"x",
                internet_message_id="<pyx-test-abc@other.test>",
            )
        )
    for ident in ("1", "2", "99", "abc", "-1"):
        assert (await admin.browser.get(f"/admin/domains/1/send-test/{ident}")).status == 404
    page = await (await admin.browser.get("/admin/domains/1?test=1")).text()
    assert "Waiting to be sent" not in page and "secret" not in page


# -- the preflight ----------------------------------------------------------------------------


async def test_the_preflight_says_when_mail_can_leave(
    make_web: WebFactory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def reached() -> mailtest.Preflight:
        return mailtest.Preflight(True, "gmail-smtp-in.l.google.com", f"220 mx.google.com {SCRIPT}")

    monkeypatch.setattr(mailtest, "preflight_outbound25", reached)
    admin = await _ready(make_web, tmp_path)
    page = await _post(admin, "/admin/domains/1/preflight")
    body = await page.text()
    assert page.status == 200 and "gmail-smtp-in.l.google.com" in body
    assert "Outgoing mail can leave" in body and "<script>alert(1)" not in body


async def test_the_preflight_says_what_to_do_when_port_25_is_blocked(
    make_web: WebFactory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def blocked() -> mailtest.Preflight:
        return mailtest.Preflight(False, reason="mx.test: TimeoutError")

    monkeypatch.setattr(mailtest, "preflight_outbound25", blocked)
    admin = await _ready(make_web, tmp_path)
    body = await (await _post(admin, "/admin/domains/1/preflight")).text()
    assert "could not open a connection" in body and "block outgoing port 25" in body
    assert "TimeoutError" in body


async def test_the_preflight_engine_reads_the_greeting_and_tries_the_next_provider() -> None:
    asked: list[str] = []

    async def lookup(domain: str) -> str | None:
        asked.append(domain)
        return None if domain == "gmail.com" else "mx.outlook.test"

    async def connect(host: str) -> str:
        return "220 hello \x00\x1b[31m there\r\n"

    result = await mailtest.preflight_outbound25(lookup=lookup, connect=connect)
    assert asked == ["gmail.com", "outlook.com"]
    assert result.reached and result.host == "mx.outlook.test"
    assert "\x1b" not in result.banner and result.banner.startswith("220 hello")

    async def refuse(host: str) -> str:
        raise TimeoutError

    none = await mailtest.preflight_outbound25(lookup=lookup, connect=refuse)
    assert not none.reached and "TimeoutError" in none.reason


async def test_the_preflight_failing_is_a_result_not_a_crash(
    make_web: WebFactory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def boom() -> mailtest.Preflight:
        raise RuntimeError(SCRIPT)

    monkeypatch.setattr(mailtest, "preflight_outbound25", boom)
    admin = await _ready(make_web, tmp_path)
    response = await _post(admin, "/admin/domains/1/preflight")
    body = await response.text()
    assert response.status == 200 and "could not open a connection" in body
    assert "<script>alert(1)" not in body
