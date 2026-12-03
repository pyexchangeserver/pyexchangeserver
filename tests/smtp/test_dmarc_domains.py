"""MD1 A4: reports for more than one domain show separately (summary, text, JSON)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from pyexchangeserver import dmarc_reports as dr
from smtp.test_dmarc_reports import Rec, xml_report

NOW = datetime(2026, 10, 16, 12, 0, tzinfo=UTC)
GOOD = "203.0.113.25"
BAD = "203.0.113.5"


def _reports() -> list[dr.Report]:
    alias_dkim = [("example.net", "pass", "s2")]
    xmls = [
        xml_report(org="google.com", report_id="g1", records=[Rec(ip=GOOD, count=120)]),
        xml_report(
            org="google.com",
            report_id="g2",
            domain="example.net",
            policy="<adkim>r</adkim><aspf>r</aspf><p>quarantine</p><pct>100</pct>",
            records=[
                Rec(
                    ip=GOOD,
                    count=8,
                    header_from="example.net",
                    envelope_from="example.net",
                    dkim_results=alias_dkim,
                    spf_results=[("example.net", "pass", "mfrom")],
                ),
                Rec(
                    ip=BAD,
                    count=2,
                    dkim="fail",
                    spf="fail",
                    header_from="example.net",
                    envelope_from="evil.example",
                    dkim_results=[],
                    spf_results=[("evil.example", "pass", "mfrom")],
                ),
            ],
        ),
        xml_report(
            org="Yahoo",
            report_id="y1",
            domain="example.net",
            end=NOW - timedelta(hours=3),
            records=[Rec(ip=GOOD, count=4, header_from="example.net", dkim="fail")],
        ),
    ]
    return [dr.parse_report(x) for x in xmls]


def test_the_summary_groups_by_the_reported_policy_domain() -> None:
    summary = dr.summarize(_reports(), days=7, now=NOW)
    assert summary.domains == ["example.net", "example.org"]
    assert list(summary.by_domain) == ["example.net", "example.org"]
    primary, alias = summary.by_domain["example.org"], summary.by_domain["example.net"]
    assert (primary.reports, primary.messages, primary.dmarc_pass, primary.failed) == (
        1,
        120,
        120,
        0,
    )
    assert (alias.reports, alias.messages, alias.dmarc_pass, alias.failed) == (2, 14, 12, 2)
    assert (alias.spf_aligned, alias.dkim_aligned) == (12, 8)
    assert alias.policy is not None and alias.policy.p == "none"  # the newest (Yahoo) report
    assert summary.messages == 134  # the totals still add up over everything


def test_a_failing_source_names_the_domains_it_used() -> None:
    summary = dr.summarize(_reports(), days=7, now=NOW)
    failing = {s.ip: s for _org, s in summary.failing_sources()}
    assert failing[BAD].domains == {"example.net"}
    assert GOOD not in failing  # it passed DMARC for both domains (SPF aligned)


def test_json_has_a_block_per_domain() -> None:
    data = dr.to_json(dr.summarize(_reports(), days=7, now=NOW))
    assert data["domains"] == ["example.net", "example.org"]
    assert data["by_domain"]["example.org"]["messages"] == 120
    assert data["by_domain"]["example.org"]["failing_messages"] == 0
    assert data["by_domain"]["example.net"]["messages"] == 14
    assert data["by_domain"]["example.net"]["failing_messages"] == 2
    assert data["by_domain"]["example.net"]["policy"]["p"] == "none"
    assert all("domains" in s for s in data["failing"]["sources"])


def test_text_shows_the_domains_separately_when_there_are_two() -> None:
    text = dr.render_text(dr.summarize(_reports(), days=7, now=NOW))
    assert "DMARC aggregate reports for example.net, example.org" in text
    assert "per domain:" in text
    assert "  example.org: 120 msg in 1 report(s), DMARC pass 100.0%" in text
    assert "  example.net: 14 msg in 2 report(s), DMARC pass 85.7%" in text
    assert "policy seen by receivers" not in text  # one line cannot be right for both


def test_a_single_domain_reads_as_before() -> None:
    summary = dr.summarize([dr.parse_report(xml_report())], days=7, now=NOW)
    text = dr.render_text(summary)
    assert "per domain:" not in text
    assert "policy seen by receivers: p=none" in text
    assert list(summary.by_domain) == ["example.org"]
