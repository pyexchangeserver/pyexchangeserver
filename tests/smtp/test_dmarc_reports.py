"""DMARC aggregate reports -- parsing, collection from the report mailbox, the
summary, and ``pyexchange-admin dmarc-report`` / ``add-user --no-login``.

The reports are built here in the shapes the real receivers send (Google: zip; Yahoo / Microsoft:
gzip; Mimecast: gzip inside a MIME wrapper, ...) plus the hostile ones (entities, bombs,
truncation).
Nothing touches the network or a real mailbox.
"""

from __future__ import annotations

import email
import gzip
import io
import json
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver import dmarc_reports as dr
from pyexchangeserver.admin import cli
from pyexchangeserver.config import Config
from pyexchangeserver.delivery import deliver
from pyexchangeserver.store import (
    Item,
    SpecialFolder,
    User,
    create_user,
    session_scope,
    user_by_address,
)
from pyexchangeserver.store.service import folder_by_role

NOW = datetime(2026, 10, 16, 12, 0, tzinfo=UTC)
DAY = 86400
REPORT_ADDRESS = "dmarc-reports@example.org"


# --------------------------------------------------------------------------- #
# Builders
# --------------------------------------------------------------------------- #


@dataclass
class Rec:
    ip: str = "203.0.113.25"
    count: int | str | None = 3
    disposition: str = "none"
    dkim: str = "pass"
    spf: str = "pass"
    header_from: str = "example.org"
    envelope_from: str | None = "example.org"
    dkim_results: Sequence[tuple[str, str, str]] = (("example.org", "pass", "default"),)
    spf_results: Sequence[tuple[str, str, str]] = (("example.org", "pass", "mfrom"),)
    reasons: Sequence[tuple[str, str]] = ()


def _rec_xml(r: Rec, *, identities: bool = False) -> str:
    count = "" if r.count is None else f"<count>{r.count}</count>"
    reasons = "".join(
        f"<reason><type>{t}</type><comment>{c}</comment></reason>" for t, c in r.reasons
    )
    tag = "identities" if identities else "identifiers"
    env = f"<envelope_from>{r.envelope_from}</envelope_from>" if r.envelope_from else ""
    dkim = "".join(
        f"<dkim><domain>{d}</domain><result>{res}</result><selector>{sel}</selector></dkim>"
        for d, res, sel in r.dkim_results
    )
    spf = "".join(
        f"<spf><domain>{d}</domain><result>{res}</result><scope>{sc}</scope></spf>"
        for d, res, sc in r.spf_results
    )
    return (
        f"<record><row><source_ip>{r.ip}</source_ip>{count}<policy_evaluated>"
        f"<disposition>{r.disposition}</disposition><dkim>{r.dkim}</dkim><spf>{r.spf}</spf>"
        f"{reasons}</policy_evaluated></row><{tag}><header_from>{r.header_from}</header_from>"
        f"{env}</{tag}><auth_results>{dkim}{spf}</auth_results></record>"
    )


def xml_report(
    *,
    org: str = "google.com",
    report_id: str = "1001",
    end: datetime = NOW - timedelta(hours=6),
    span: timedelta = timedelta(days=1),
    records: Sequence[Rec] = (Rec(),),
    domain: str = "example.org",
    namespace: str = "",
    identities: bool = False,
    millis: bool = False,
    declaration: str = '<?xml version="1.0" encoding="UTF-8"?>',
    policy: str = "<adkim>r</adkim><aspf>r</aspf><p>none</p><sp>none</sp><pct>100</pct>",
) -> bytes:
    scale = 1000 if millis else 1
    begin_ts = int((end - span).timestamp()) * scale
    end_ts = int(end.timestamp()) * scale
    ns = f' xmlns="{namespace}"' if namespace else ""
    body = (
        f"{declaration}<feedback{ns}><version>1.0</version><report_metadata>"
        f"<org_name>{org}</org_name><email>noreply@{org}</email><report_id>{report_id}</report_id>"
        f"<date_range><begin>{begin_ts}</begin><end>{end_ts}</end></date_range></report_metadata>"
        f"<policy_published><domain>{domain}</domain>{policy}</policy_published>"
        + "".join(_rec_xml(r, identities=identities) for r in records)
        + "</feedback>"
    )
    return body.encode("utf-8")


def as_zip(xml: bytes, name: str = "report.xml") -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(name, xml)
    return buffer.getvalue()


def mime(
    attachment: bytes | None,
    *,
    filename: str = "report.zip",
    ctype: str = "application/zip",
    sender: str = "noreply-dmarc-support@google.com",
    subject: str = "Report domain: example.org",
    note: str = "This is a DMARC aggregate report.",
) -> bytes:
    message = EmailMessage()
    message["From"] = sender
    message["To"] = REPORT_ADDRESS
    message["Subject"] = subject
    message["Message-ID"] = (
        f"<{abs(hash((subject, filename, attachment))) % 10**12}@reporter.example>"
    )
    message.set_content(note)
    if attachment is not None:
        maintype, _, subtype = ctype.partition("/")
        message.add_attachment(attachment, maintype=maintype, subtype=subtype, filename=filename)
    return message.as_bytes()


# --------------------------------------------------------------------------- #
# Parsing one report
# --------------------------------------------------------------------------- #


def test_parse_the_rfc_shape() -> None:
    report = dr.parse_report(
        xml_report(
            org="google.com",
            report_id="rid-1",
            records=[
                Rec(
                    ip="198.51.100.7",
                    count=12,
                    disposition="quarantine",
                    dkim="fail",
                    spf="pass",
                    envelope_from="bounce.example",
                    dkim_results=[
                        ("other.example", "fail", "s1"),
                        ("example.org", "pass", "default"),
                    ],
                    spf_results=[("bounce.example", "pass", "mfrom")],
                    reasons=[("forwarded", "via a list")],
                )
            ],
        ),
        "google.com!example.org!1!2.xml",
    )
    assert (report.org, report.report_id, report.email) == (
        "google.com",
        "rid-1",
        "noreply@google.com",
    )
    assert report.end - report.begin == timedelta(days=1)
    assert report.policy == dr.Policy(
        "example.org", p="none", sp="none", pct="100", adkim="r", aspf="r"
    )
    (record,) = report.records
    assert (record.source_ip, record.count, record.disposition) == (
        "198.51.100.7",
        12,
        "quarantine",
    )
    assert (record.dkim, record.spf, record.dmarc_pass) == ("fail", "pass", True)
    assert record.header_from == "example.org" and record.envelope_from == "bounce.example"
    assert record.dkim_results == (
        dr.AuthResult("other.example", "fail", "s1"),
        dr.AuthResult("example.org", "pass", "default"),
    )
    assert record.spf_results == (dr.AuthResult("bounce.example", "pass", "mfrom"),)
    assert record.reasons == ("forwarded via a list",)
    assert report.filename.endswith(".xml") and report.messages == 12


def test_a_record_that_passes_neither_is_a_dmarc_fail() -> None:
    report = dr.parse_report(
        xml_report(records=[Rec(dkim="fail", spf="fail", disposition="reject")])
    )
    assert report.records[0].dmarc_pass is False


@pytest.mark.parametrize(
    "variant",
    [
        {"namespace": "http://dmarc.org/dmarc-xml/0.1"},
        {"identities": True},  # the pre-RFC element name some senders still use
        {"millis": True},
        {"declaration": ""},
        {"declaration": '<?xml version="1.0" encoding="UTF-8" ?>\n'},
        {"declaration": '﻿<?xml version="1.0"?>'},
        {"declaration": '<?xml version="1.0" encoding="us-ascii"?>'},
        {"domain": "EXAMPLE.ORG"},
    ],
)
def test_real_world_variants_parse(variant: dict[str, Any]) -> None:
    report = dr.parse_report(xml_report(**variant))
    assert report.policy.domain == "example.org"
    assert report.records[0].header_from == "example.org"
    assert report.records[0].count == 3
    assert abs((report.end - (NOW - timedelta(hours=6))).total_seconds()) < 1


def test_missing_count_means_one_and_upper_case_results_are_read() -> None:
    report = dr.parse_report(
        xml_report(records=[Rec(count=None, dkim="PASS", spf="Fail", disposition="NONE")])
    )
    (record,) = report.records
    assert (record.count, record.dkim, record.spf, record.disposition) == (
        1,
        "pass",
        "fail",
        "none",
    )


def test_ipv6_sources_and_records_without_an_address_are_handled() -> None:
    report = dr.parse_report(
        xml_report(records=[Rec(ip="2001:db8:c012:1::1"), Rec(ip=""), Rec(ip="198.51.100.7")])
    )
    assert [r.source_ip for r in report.records] == ["2001:db8:c012:1::1", "198.51.100.7"]


def test_a_wrong_encoding_declaration_is_survived() -> None:
    latin = xml_report(org="Société", declaration='<?xml version="1.0" encoding="UTF-8"?>')
    latin = latin.decode("utf-8").encode("latin-1")  # the declaration says UTF-8, the bytes are not
    assert dr.parse_report(latin).org == "Société"


def test_iso_times_are_accepted() -> None:
    text = xml_report().decode()
    begin = text[text.index("<begin>") + 7 : text.index("</begin>")]
    iso = datetime.fromtimestamp(int(begin), UTC).isoformat()
    report = dr.parse_report(
        text.replace(f"<begin>{begin}</begin>", f"<begin>{iso}</begin>").encode()
    )
    assert report.begin == datetime.fromtimestamp(int(begin), UTC)


@pytest.mark.parametrize(
    "document",
    [
        b"",
        b"not xml at all",
        b"<html><body>hi</body></html>",
        b"<feedback></feedback>",
        b"<feedback><report_metadata/><policy_published/></feedback>",
        b'<?xml version="1.0"?><feedback><report_metadata><date_range><begin>x</begin><end>y</end>'
        b"</date_range></report_metadata><policy_published><domain>a.example</domain>"
        b"</policy_published></feedback>",
    ],
)
def test_a_document_that_is_not_a_report_is_a_report_error(document: bytes) -> None:
    with pytest.raises(dr.ReportError):
        dr.parse_report(document)


def test_a_report_without_a_domain_is_refused() -> None:
    with pytest.raises(dr.ReportError, match="domain"):
        dr.parse_report(xml_report(domain=""))


def test_entities_and_external_references_are_never_expanded() -> None:
    bomb = (
        b'<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY a "aaaaaaaaaa">'
        b'<!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;">]><feedback>&b;</feedback>'
    )
    xxe = (
        b'<?xml version="1.0"?><!DOCTYPE f [<!ENTITY x SYSTEM "file:///etc/passwd">]>'
        b"<feedback><report_metadata><org_name>&x;</org_name></report_metadata></feedback>"
    )
    for document in (bomb, xxe):
        with pytest.raises(dr.ReportError, match="refused XML construct"):
            dr.parse_report(document)


def test_a_harmless_doctype_is_tolerated() -> None:
    text = xml_report().decode()
    with_doctype = text.replace("<feedback>", '<!DOCTYPE feedback SYSTEM "dmarc.dtd"><feedback>', 1)
    assert dr.parse_report(with_doctype.encode()).policy.domain == "example.org"


# --------------------------------------------------------------------------- #
# Finding the XML in a message
# --------------------------------------------------------------------------- #


def _payload_names(raw: bytes) -> list[str]:
    return [name for name, _ in dr.report_payloads(raw)]


#: Named by file name and type: the bytes hold a gzip / zip time stamp, so an id made of them would
#: differ from run to run (and break ``--lf`` and deselection by id).
_WRAPPED = [
    (as_zip(xml_report()), "google.com!example.org!1!2.zip", "application/zip"),
    (as_zip(xml_report()), "report.zip", "application/x-zip-compressed"),
    (gzip.compress(xml_report()), "yahoo.com!example.org!1!2.xml.gz", "application/gzip"),
    (gzip.compress(xml_report()), "report.xml.gz", "application/x-gzip"),
    (gzip.compress(gzip.compress(xml_report())), "twice.xml.gz", "application/gzip"),
    (xml_report(), "report.xml", "text/xml"),
    (xml_report(), "report.xml", "application/xml"),
    (xml_report(), "", "application/octet-stream"),
    (gzip.compress(xml_report()), "no-extension", "application/octet-stream"),
    (as_zip(gzip.compress(xml_report()), "inner.xml.gz"), "nested.zip", "application/zip"),
]


@pytest.mark.parametrize(
    ("attachment", "filename", "ctype"),
    _WRAPPED,
    ids=[f"{filename or '(no name)'}-{ctype}" for _, filename, ctype in _WRAPPED],
)
def test_the_xml_is_found_whatever_wraps_it(attachment: bytes, filename: str, ctype: str) -> None:
    payloads = list(dr.report_payloads(mime(attachment, filename=filename, ctype=ctype)))
    assert len(payloads) == 1
    assert dr.parse_report(payloads[0][1]).policy.domain == "example.org"


def test_a_zip_with_several_documents_yields_each() -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("a.xml", xml_report(report_id="a"))
        archive.writestr("b.xml", xml_report(report_id="b"))
        archive.writestr("readme.txt", b"hello")
    ids = {dr.parse_report(x).report_id for _, x in dr.report_payloads(mime(buffer.getvalue()))}
    assert ids == {"a", "b"}


def test_a_message_without_a_report_yields_nothing() -> None:
    assert _payload_names(mime(None)) == []
    assert _payload_names(mime(b"just some text", filename="x.txt", ctype="text/plain")) == []
    assert _payload_names(mime(b"\x89PNG\r\n", filename="x.png", ctype="image/png")) == []
    assert _payload_names(b"") == []
    assert _payload_names(b"\x00\x01\x02 not mime") == []


def test_a_report_forwarded_inside_a_message_is_found() -> None:
    inner = mime(gzip.compress(xml_report()), filename="r.xml.gz", ctype="application/gzip")
    outer = EmailMessage()
    outer["From"] = "owner@example.org"
    outer["To"] = REPORT_ADDRESS
    outer["Subject"] = "Fwd: report"
    outer.set_content("see below")
    outer.add_attachment(email.message_from_bytes(inner))  # a parsed message/rfc822 part
    assert len(_payload_names(outer.as_bytes())) == 1


def test_a_truncated_gzip_is_unusable_not_fatal() -> None:
    half = gzip.compress(xml_report())[:60]
    for _, document in dr.report_payloads(
        mime(half, filename="r.xml.gz", ctype="application/gzip")
    ):
        with pytest.raises(dr.ReportError):
            dr.parse_report(document)


def test_a_gzip_bomb_and_a_zip_bomb_are_not_unpacked(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dr, "MAX_XML_BYTES", 100_000)
    huge = b"<feedback>" + b"x" * 5_000_000 + b"</feedback>"
    assert (
        _payload_names(mime(gzip.compress(huge), filename="b.xml.gz", ctype="application/gzip"))
        == []
    )
    assert _payload_names(mime(as_zip(huge), filename="b.zip")) == []
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for n in range(dr.MAX_ZIP_MEMBERS + 10):
            archive.writestr(f"{n}.xml", b"<feedback/>")
    assert len(_payload_names(mime(buffer.getvalue()))) == dr.MAX_ZIP_MEMBERS


def test_deep_nesting_stops(monkeypatch: pytest.MonkeyPatch) -> None:
    data = xml_report()
    for _ in range(dr.MAX_NESTING + 3):
        data = gzip.compress(data)
    assert _payload_names(mime(data, filename="deep.gz", ctype="application/gzip")) == []


def test_an_oversized_attachment_is_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dr, "MAX_ATTACHMENT_BYTES", 100)
    assert _payload_names(mime(gzip.compress(xml_report()), ctype="application/gzip")) == []


# --------------------------------------------------------------------------- #
# The mailbox and the summary
# --------------------------------------------------------------------------- #


@pytest.fixture
def mailbox(factory: sessionmaker[Session]) -> sessionmaker[Session]:
    with session_scope(factory) as session:
        create_user(session, REPORT_ADDRESS, "unused")
        create_user(session, "alex@example.org", "pw")
    return factory


def _put(
    factory: sessionmaker[Session],
    raw: bytes,
    *,
    role: SpecialFolder = SpecialFolder.INBOX,
    address: str = REPORT_ADDRESS,
) -> None:
    with session_scope(factory) as session:
        user = user_by_address(session, address)
        assert user is not None and user.mailbox is not None
        deliver(session, user.mailbox, raw, folder_role=role, hooks=False)


def _google(report_id: str, records: Sequence[Rec], **kw: Any) -> bytes:
    return mime(
        as_zip(xml_report(org="google.com", report_id=report_id, records=records, **kw)),
        filename=f"google.com!example.org!{report_id}.zip",
    )


def _yahoo(report_id: str, records: Sequence[Rec], **kw: Any) -> bytes:
    return mime(
        gzip.compress(xml_report(org="Yahoo", report_id=report_id, records=records, **kw)),
        filename=f"yahoo!example.org!{report_id}.xml.gz",
        ctype="application/gzip",
        sender="dmarc-noreply@yahoo.com",
    )


OURS = "203.0.113.25"
BAD = "203.0.113.50"


def _collect(factory: sessionmaker[Session], **kw: Any) -> dr.Collected:
    return dr.collect(factory, REPORT_ADDRESS, since=NOW - timedelta(days=30), **kw)


def test_collect_reads_inbox_and_junk_but_not_deleted_sent_or_other_mailboxes(
    mailbox: sessionmaker[Session],
) -> None:
    _put(mailbox, _google("inbox", [Rec(ip=OURS)]))
    _put(mailbox, _google("junk", [Rec(ip=OURS)]), role=SpecialFolder.JUNK)
    _put(mailbox, _google("deleted", [Rec(ip=OURS)]), role=SpecialFolder.DELETED)
    _put(mailbox, _google("sent", [Rec(ip=OURS)]), role=SpecialFolder.SENT)
    _put(mailbox, _google("someone-else", [Rec(ip=OURS)]), address="alex@example.org")
    _put(mailbox, mime(None, subject="a human wrote this"))
    got = _collect(mailbox)
    assert sorted(r.report_id for r in got.reports) == ["inbox", "junk"]
    assert got.messages == 3 and got.unusable == 0


def test_collect_counts_a_repeated_report_once_and_an_unusable_one_aside(
    mailbox: sessionmaker[Session],
) -> None:
    once = _google("same", [Rec(ip=OURS, count=5)])
    _put(mailbox, once)
    _put(mailbox, mime(as_zip(xml_report(report_id="same", org="google.com")), subject="again"))
    _put(mailbox, _yahoo("same", [Rec(ip=OURS)]))  # same id, other reporter: a different report
    _put(mailbox, mime(as_zip(b"<html/>"), filename="junk.zip"))
    got = _collect(mailbox)
    assert sorted((r.org, r.report_id) for r in got.reports) == [
        ("Yahoo", "same"),
        ("google.com", "same"),
    ]
    assert got.duplicates == 1 and got.unusable == 1


def test_collect_honours_the_receive_cutoff(mailbox: sessionmaker[Session]) -> None:
    _put(mailbox, _google("fresh", [Rec(ip=OURS)]))
    assert (
        len(
            dr.collect(mailbox, REPORT_ADDRESS, since=datetime.now(UTC) - timedelta(days=1)).reports
        )
        == 1
    )
    assert (
        len(
            dr.collect(mailbox, REPORT_ADDRESS, since=datetime.now(UTC) + timedelta(days=1)).reports
        )
        == 0
    )


def test_collect_of_an_unknown_mailbox_raises(mailbox: sessionmaker[Session]) -> None:
    with pytest.raises(LookupError):
        dr.collect(mailbox, "nobody@example.org", since=NOW)


def test_find_the_report_mailbox(mailbox: sessionmaker[Session]) -> None:
    assert dr.find_report_mailbox(mailbox, None) == REPORT_ADDRESS
    assert dr.find_report_mailbox(mailbox, "Alex@Example.org") == "alex@example.org"
    assert dr.find_report_mailbox(mailbox, "nobody@example.org") is None
    with session_scope(mailbox) as session:
        create_user(session, "dmarc-reports@other.example", "pw")
    assert dr.find_report_mailbox(mailbox, None) is None  # ambiguous: ask


def _reports() -> list[dr.Report]:
    xmls = [
        xml_report(
            org="google.com",
            report_id="g1",
            records=[
                Rec(ip=OURS, count=120),
                Rec(
                    ip=BAD,
                    count=3,
                    dkim="fail",
                    spf="fail",
                    disposition="none",
                    envelope_from="x.example",
                    dkim_results=[("x.example", "pass", "k1")],
                    spf_results=[("x.example", "pass", "mfrom")],
                ),
                Rec(
                    ip="198.51.100.9",
                    count=10,
                    dkim="fail",
                    spf="pass",
                    reasons=[("forwarded", "list")],
                ),
            ],
        ),
        xml_report(org="Yahoo", report_id="y1", records=[Rec(ip=OURS, count=20, spf="fail")]),
        xml_report(
            org="google.com",
            report_id="g0",
            end=NOW - timedelta(days=20),  # too old for a week
            records=[Rec(ip="192.0.2.99", count=1000, dkim="fail", spf="fail")],
        ),
    ]
    return [dr.parse_report(x) for x in xmls]


def test_summary_groups_by_reporter_and_source_and_flags_the_failures() -> None:
    summary = dr.summarize(_reports(), days=7, now=NOW)
    assert (summary.reports, summary.messages, summary.domains) == (2, 153, ["example.org"])
    assert [r.org for r in summary.reporters] == ["google.com", "Yahoo"]  # biggest first
    google = summary.reporters[0]
    assert (google.reports, google.messages) == (1, 133)
    ours = google.sources[OURS]
    assert (ours.count, ours.spf_aligned, ours.dkim_aligned, ours.dmarc_pass, ours.failed) == (
        120,
        120,
        120,
        120,
        0,
    )
    bad = google.sources[BAD]
    assert (bad.failed, bad.dmarc_pass) == (3, 0)
    assert bad.envelope_from == {"x.example"} and bad.dkim_domains == {"x.example"}
    forwarded = google.sources["198.51.100.9"]
    assert (forwarded.dmarc_pass, forwarded.dkim_aligned, forwarded.spf_aligned) == (10, 0, 10)
    assert forwarded.reasons == {"forwarded list"}
    assert [(org, s.ip, s.failed) for org, s in summary.failing_sources()] == [
        ("google.com", BAD, 3)
    ]
    assert summary.failed_messages == 3
    assert summary.aligned == (150, 130, 140)  # (pass, spf aligned, dkim aligned)
    assert summary.policy is not None and summary.policy.p == "none"


def test_a_longer_window_includes_the_old_report() -> None:
    summary = dr.summarize(_reports(), days=30, now=NOW)
    assert summary.reports == 3 and summary.messages == 1153
    assert {s.ip for _, s in summary.failing_sources()} == {BAD, "192.0.2.99"}


def test_the_same_source_seen_by_two_reports_is_added_up() -> None:
    a = dr.parse_report(xml_report(report_id="1", records=[Rec(ip=OURS, count=4)]))
    b = dr.parse_report(xml_report(report_id="2", records=[Rec(ip=OURS, count=6, spf="fail")]))
    (google,) = dr.summarize([a, b], days=7, now=NOW).reporters
    assert (google.reports, google.sources[OURS].count, google.sources[OURS].spf_aligned) == (
        2,
        10,
        4,
    )


def test_text_report_names_the_failing_source_and_says_what_to_do() -> None:
    summary = dr.summarize(_reports(), days=7, now=NOW)
    dr.resolve_names(summary, {BAD: "mail.bad.example", OURS: "mail.example.org"}.get)
    text = dr.render_text(summary, mailbox=REPORT_ADDRESS)
    assert "DMARC aggregate reports for example.org" in text
    assert "== google.com: 1 report(s), 133 message(s)" in text and "== Yahoo" in text
    assert f"{OURS} (mail.example.org): 120 msg" in text
    assert f"{BAD} (mail.bad.example)" in text and "FAIL DMARC" in text and "ATTENTION" in text
    assert "3 message(s) (2.0%)" in text
    assert (
        "forwarded list" not in text or "override" in text
    )  # reasons are detail, shown for failures


def test_an_empty_period_says_why() -> None:
    text = dr.render_text(dr.summarize([], days=7, now=NOW))
    assert "No reports in this period" in text and "rua=" in text
    assert "ATTENTION" not in text


def test_a_clean_period_says_so() -> None:
    clean = [dr.parse_report(xml_report(records=[Rec(count=5)]))]
    assert "Every reported message passed DMARC." in dr.render_text(
        dr.summarize(clean, days=7, now=NOW)
    )


def test_json_is_plain_data() -> None:
    summary = dr.summarize(_reports(), days=7, now=NOW)
    data = dr.to_json(summary, mailbox=REPORT_ADDRESS)
    json.dumps(data)  # serialisable
    assert data["reports"] == 2 and data["messages"] == 153
    assert data["failing"]["messages"] == 3
    assert (
        data["failing"]["sources"][0]["ip"] == BAD
        and data["failing"]["sources"][0]["org"] == "google.com"
    )
    assert data["reporters"][0] == {"org": "google.com", "reports": 1, "messages": 133}
    assert data["policy"]["p"] == "none"


def test_name_lookup_is_bounded_and_prefers_the_failing_sources() -> None:
    reports = [
        dr.parse_report(
            xml_report(
                records=[Rec(ip=f"198.51.100.{n}", count=n + 1) for n in range(1, 60)]
                + [Rec(ip=BAD, count=1, dkim="fail", spf="fail")]
            )
        )
    ]
    summary = dr.summarize(reports, days=7, now=NOW)
    asked: list[str] = []

    def lookup(ip: str) -> str | None:
        asked.append(ip)
        return f"host-{ip}"

    dr.resolve_names(summary, lookup, limit=10)
    assert len(asked) == 10 and asked[0] == BAD  # the failing source is always asked first
    google = summary.reporters[0]
    assert google.sources[BAD].rdns == f"host-{BAD}"
    assert sum(1 for s in google.sources.values() if s.rdns) == 10


# --------------------------------------------------------------------------- #
# The admin commands
# --------------------------------------------------------------------------- #


def _admin(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, factory: sessionmaker[Session], *argv: str
) -> int:
    url = factory.kw["bind"].url.render_as_string(hide_password=False)
    monkeypatch.setenv("PYEXCHANGE_DATABASE_URL", url)
    return cli.main(list(argv))


def test_dmarc_report_command_prints_the_text_and_the_json(
    mailbox: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Any,
) -> None:
    now = datetime.now(UTC)
    _put(
        mailbox,
        mime(
            as_zip(
                xml_report(
                    org="google.com",
                    report_id="cli",
                    end=now - timedelta(hours=2),
                    records=[Rec(ip=OURS, count=7), Rec(ip=BAD, count=2, dkim="fail", spf="fail")],
                )
            )
        ),
    )
    assert _admin(tmp_path, monkeypatch, mailbox, "dmarc-report", "--no-dns") == 0
    text = capsys.readouterr().out
    assert "example.org" in text and BAD in text and "ATTENTION" in text and "9 messages" in text
    assert (
        _admin(tmp_path, monkeypatch, mailbox, "dmarc-report", "--no-dns", "--json", "--days", "3")
        == 0
    )
    data = json.loads(capsys.readouterr().out)
    assert data["mailbox"] == REPORT_ADDRESS and data["days"] == 3 and data["messages"] == 9
    assert data["failing"]["sources"][0]["ip"] == BAD


def test_dmarc_report_command_errors(
    factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Any,
) -> None:
    assert _admin(tmp_path, monkeypatch, factory, "dmarc-report") == 1  # no such mailbox
    assert "add-user dmarc-reports@<domain> --no-login" in capsys.readouterr().err
    assert _admin(tmp_path, monkeypatch, factory, "dmarc-report", "--days", "0") == 1


def test_dmarc_report_command_reads_the_configured_address(
    mailbox: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Any,
) -> None:
    with session_scope(mailbox) as session:
        create_user(session, "dmarc-reports@other.example", "pw")  # now ambiguous
    assert _admin(tmp_path, monkeypatch, mailbox, "dmarc-report") == 1
    capsys.readouterr()
    monkeypatch.setenv("PYEXCHANGE_DMARC_REPORT_ADDRESS", REPORT_ADDRESS.upper())
    assert Config.from_env().dmarc_report_address == REPORT_ADDRESS
    assert _admin(tmp_path, monkeypatch, mailbox, "dmarc-report", "--no-dns") == 0
    assert REPORT_ADDRESS in capsys.readouterr().out


def test_dmarc_report_command_does_not_write(
    mailbox: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Any,
) -> None:
    _put(mailbox, _google("ro", [Rec(ip=OURS)], end=datetime.now(UTC) - timedelta(hours=1)))
    with session_scope(mailbox) as session:
        before = session.scalar(select(Item.change_number).order_by(Item.change_number.desc()))
    _admin(tmp_path, monkeypatch, mailbox, "dmarc-report", "--no-dns")
    with session_scope(mailbox) as session:
        assert (
            session.scalar(select(Item.change_number).order_by(Item.change_number.desc())) == before
        )


def test_add_user_no_login_makes_a_mailbox_nobody_can_sign_in_to(
    factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Any,
) -> None:
    from pyexchangeserver.eas.auth import AuthCache, AuthError, authenticate
    from pyexchangeserver.security import verify_password

    assert _admin(tmp_path, monkeypatch, factory, "add-user", REPORT_ADDRESS, "--no-login") == 0
    out = capsys.readouterr().out
    assert "no-login mailbox" in out
    with session_scope(factory) as session:
        user = user_by_address(session, REPORT_ADDRESS)
        assert user is not None and user.mailbox is not None
        assert folder_by_role(session, user.mailbox.id, SpecialFolder.INBOX) is not None
        assert user.password_hash.startswith("$argon2")
        for guess in ("", "password", "dmarc-reports", REPORT_ADDRESS):
            assert verify_password(user.password_hash, guess) is False
            with pytest.raises(AuthError):
                authenticate(session, (REPORT_ADDRESS, guess), AuthCache())
    # two such mailboxes do not share a password
    assert (
        _admin(tmp_path, monkeypatch, factory, "add-user", "other@example.org", "--no-login") == 0
    )
    with session_scope(factory) as session:
        first = session.scalar(
            select(User.password_hash).where(User.primary_address == REPORT_ADDRESS)
        )
        second = session.scalar(
            select(User.password_hash).where(User.primary_address == "other@example.org")
        )
        assert first != second
    # and the flag excludes an explicit password
    assert (
        _admin(
            tmp_path,
            monkeypatch,
            factory,
            "add-user",
            "x@example.org",
            "--no-login",
            "--password",
            "p",
        )
        == 1
    )
    assert "cannot be combined" in capsys.readouterr().err


# Literal reports in the shape the big receivers send, with every element this parser does not
# use (extra_contact_info, np, fo, envelope_to, human_result, extensions, comments ...).
GOOGLE_LIKE = b"""<?xml version="1.0" encoding="UTF-8" ?>
<feedback>
  <version>1.0</version>
  <report_metadata>
    <org_name>google.com</org_name>
    <email>noreply-dmarc-support@google.com</email>
    <extra_contact_info>https://support.google.com/a/answer/2466580</extra_contact_info>
    <report_id>13145908846552304086</report_id>
    <date_range><begin>1760486400</begin><end>1760572799</end></date_range>
  </report_metadata>
  <policy_published>
    <domain>example.org</domain><adkim>r</adkim><aspf>r</aspf><p>none</p><sp>none</sp><pct>100</pct>
    <np>none</np>
  </policy_published>
  <record>
    <row>
      <source_ip>203.0.113.25</source_ip><count>2</count>
      <policy_evaluated><disposition>none</disposition><dkim>pass</dkim><spf>pass</spf></policy_evaluated>
    </row>
    <identifiers><header_from>example.org</header_from></identifiers>
    <auth_results>
      <dkim><domain>example.org</domain><result>pass</result><selector>default</selector></dkim>
      <spf><domain>example.org</domain><result>pass</result></spf>
    </auth_results>
  </record>
</feedback>
"""

MICROSOFT_LIKE = b"""<?xml version="1.0" encoding="UTF-8"?>
<feedback xmlns="http://dmarc.org/dmarc-xml/0.1">
  <report_metadata>
    <org_name>Outlook.com</org_name><email>dmarcreport@microsoft.com</email>
    <report_id>8d9a3c0d7e5f4c5b9a1e2d3f4a5b6c7d</report_id>
    <date_range><begin>1760486400</begin><end>1760572800</end></date_range>
  </report_metadata>
  <policy_published>
    <domain>example.org</domain><adkim>r</adkim><aspf>r</aspf><p>none</p><sp>none</sp><pct>100</pct><fo>0</fo>
  </policy_published>
  <record>
    <row>
      <source_ip>2001:db8:c012:1::1</source_ip><count>1</count>
      <policy_evaluated>
        <disposition>none</disposition><dkim>pass</dkim><spf>fail</spf>
        <reason><type>other</type><comment>SPF not aligned (hop)</comment></reason>
      </policy_evaluated>
    </row>
    <identifiers>
      <envelope_to>outlook.com</envelope_to><envelope_from>example.org</envelope_from>
      <header_from>example.org</header_from>
    </identifiers>
    <auth_results>
      <dkim><domain>example.org</domain><selector>default</selector><result>pass</result>
        <human_result></human_result></dkim>
      <spf><domain>example.org</domain><scope>mfrom</scope><result>softfail</result></spf>
    </auth_results>
  </record>
  <extensions/>
</feedback>
"""


def test_literal_receiver_reports_parse() -> None:
    google = dr.parse_report(GOOGLE_LIKE)
    assert (google.org, google.report_id) == ("google.com", "13145908846552304086")
    assert google.begin == datetime.fromtimestamp(1760486400, UTC)
    assert google.records[0].count == 2 and google.records[0].dmarc_pass
    microsoft = dr.parse_report(MICROSOFT_LIKE)
    (record,) = microsoft.records
    assert microsoft.org == "Outlook.com" and record.source_ip == "2001:db8:c012:1::1"
    assert (record.spf, record.dkim, record.dmarc_pass) == ("fail", "pass", True)
    assert record.spf_results == (dr.AuthResult("example.org", "softfail", "mfrom"),)
    assert record.reasons == ("other SPF not aligned (hop)",)
