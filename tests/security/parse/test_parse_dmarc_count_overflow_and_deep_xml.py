"""A mailed DMARC aggregate report can crash or inflate the weekly digest job.

Attacker: (2) hostile external sender -- anyone can mail ``dmarc-reports@example.org`` (the
no-login report mailbox accepts mail from anyone by design; ``PYEXCHANGE_INBOUND_AUTH=1`` governs
SMTP session auth, not sender identity). No credentials, no interaction: a message that lands in
that mailbox is read by the weekly ``pyexchange-admin dmarc-report`` / ``pyxops.dmarc_digest`` job
the next time it runs.

(a) ``dmarc_reports._count`` does ``max(0, int(float(text)))``, catching only ``ValueError``.
    ``float("1e999")`` is a finite-looking literal that overflows to ``inf``, and ``int(inf)``
    raises ``OverflowError`` -- which ``parse_report`` propagates and ``collect`` (``except
    ReportError``) does not catch. One such report, left in the mailbox, durably breaks the
    weekly digest until an operator finds and removes it from a mailbox nobody normally reads.

(b) ``dmarc_reports._root`` parses the report XML with ``safe_et.fromstring`` (defusedxml --
    entity expansion is blocked, so this is not a classic XML bomb) up to ``MAX_XML_BYTES`` (50
    MB), but nesting depth/element count is not bounded: a deeply-nested document builds a tree
    tens of times its own size before ``parse_report`` even looks at the root tag.

Secure behaviour asserted: (a) ``collect()`` must finish and count a report with a non-finite
``<count>`` as unusable, not let ``OverflowError`` escape. (b) parsing nested report XML must not
cost wildly more memory than the document's own size -- kept to a few hundred KB here (the real
~42x ratio measured independently, confirmed at 20k/50k/100k nesting levels, stays proportional at
this scale) so proving it needs nothing near the 50 MB cap or the 1 GB probe limit.
"""

from __future__ import annotations

import gc
import tracemalloc
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage

import pytest
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver import dmarc_reports as dr
from pyexchangeserver.delivery import deliver
from pyexchangeserver.store import SpecialFolder, create_user, session_scope, user_by_address

REPORT_ADDRESS = "dmarc-reports@example.org"
NOW = datetime(2026, 10, 24, 12, 0, tzinfo=UTC)


def _report_xml(count_text: str) -> bytes:
    return (
        '<?xml version="1.0"?><feedback><report_metadata><org_name>evil.example</org_name>'
        "<email>a@evil.example</email><report_id>hostile-1</report_id><date_range>"
        "<begin>1000</begin><end>2000</end></date_range></report_metadata><policy_published>"
        "<domain>example.org</domain><p>none</p></policy_published><record><row>"
        f"<source_ip>203.0.113.9</source_ip><count>{count_text}</count><policy_evaluated>"
        "<disposition>none</disposition><dkim>fail</dkim><spf>fail</spf></policy_evaluated>"
        "</row><identifiers><header_from>example.org</header_from></identifiers></record>"
        "</feedback>"
    ).encode()


def _mail(attachment: bytes, *, filename: str = "report.xml") -> bytes:
    message = EmailMessage()
    message["From"] = "attacker@evil.example"
    message["To"] = REPORT_ADDRESS
    message["Subject"] = "Report domain: example.org"
    message.set_content("DMARC aggregate report")
    message.add_attachment(attachment, maintype="application", subtype="xml", filename=filename)
    return message.as_bytes()


def test_2a_collect_survives_a_report_with_a_non_finite_count(
    factory: sessionmaker[Session],
) -> None:
    """A hostile sender's report with <count>1e999</count> must not crash collect()."""
    with session_scope(factory) as session:
        create_user(session, REPORT_ADDRESS, "unused")
        user = user_by_address(session, REPORT_ADDRESS)
        assert user is not None and user.mailbox is not None
        deliver(
            session,
            user.mailbox,
            _mail(_report_xml("1e999")),
            folder_role=SpecialFolder.INBOX,
            hooks=False,
        )

    collected = dr.collect(factory, REPORT_ADDRESS, since=NOW - timedelta(days=30))
    assert collected.unusable == 1 and collected.reports == [], (
        f"collect() should have filed the hostile report as unusable; got "
        f"reports={collected.reports!r} unusable={collected.unusable} -- if this assertion "
        f"was never reached, OverflowError escaped collect() instead (see the traceback above)"
    )


def test_2b_deeply_nested_report_xml_does_not_amplify_memory_far_past_its_size() -> None:
    """A deeply-nested (not entity-bomb) report document must not inflate wildly in RSS."""
    depth = 20_000  # ~140 KB wire; independently measured at a steady ~42x up to 100k levels
    body = b"<a>" * depth + b"x" + b"</a>" * depth

    gc.collect()
    tracemalloc.start()
    tracemalloc.reset_peak()
    try:
        dr._root(body)  # noqa: SLF001 - exercising the exact cited function
    except dr.ReportError:
        pass  # refusing the document is the fix; what is measured is the cost of deciding
    finally:
        _current, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()

    ratio = peak / len(body)
    assert ratio < 5.0, (
        f"parsing a {len(body)} B nested (non-entity-bomb) report document peaked at "
        f"{peak / 1e6:.1f} MB ({ratio:.0f}x the wire size) -- nesting depth/element count is not "
        f"bounded ahead of defusedxml's parse, so a ~50 MB report (within MAX_XML_BYTES) could "
        f"cost on the order of 2 GB in the weekly digest process"
    )


# --------------------------------------------------------------------------- #
# Controls, and what the refusals do (added with the fix)
# --------------------------------------------------------------------------- #


def _fill_mailbox(factory: sessionmaker[Session], *documents: bytes) -> None:
    """The report mailbox, with each document mailed to it as an attachment."""
    with session_scope(factory) as session:
        create_user(session, REPORT_ADDRESS, "unused")
        user = user_by_address(session, REPORT_ADDRESS)
        assert user is not None and user.mailbox is not None
        for document in documents:
            deliver(
                session,
                user.mailbox,
                _mail(document),
                folder_role=SpecialFolder.INBOX,
                hooks=False,
            )


def _with_chain(document: bytes, chain: bytes) -> bytes:
    """``document`` with ``chain`` added as the last child of its root element."""
    return document.replace(b"</feedback>", chain + b"</feedback>")


def _declared(document: bytes, encoding: str) -> bytes:
    """``document`` with an XML declaration that names ``encoding``."""
    declaration = f'<?xml version="1.0" encoding="{encoding}"?>'.encode()
    return document.replace(b'<?xml version="1.0"?>', declaration)


def _with_two_records(document: bytes) -> bytes:
    """``document`` with its one record there twice."""
    end = document.index(b"</record>") + len(b"</record>")
    return document[:end] + document[document.index(b"<record>") : end] + document[end:]


@pytest.mark.parametrize(
    ("text", "count"),
    [
        ("7", 7),
        (" 12 ", 12),
        ("2.9", 2),
        ("-5", 0),
        ("", 1),
        ("many", 1),
        ("1000000000", 10**9),
        (str(dr.MAX_COUNT), dr.MAX_COUNT),
    ],
)
def test_2c_control_a_count_that_is_a_number_or_unreadable_reads_as_before(
    text: str, count: int
) -> None:
    """The ordinary reading is untouched: a number is the count, anything else stands for one."""
    assert dr.parse_report(_report_xml(text)).records[0].count == count


def test_2d_control_an_honest_report_is_collected_beside_the_hostile_one(
    factory: sessionmaker[Session],
) -> None:
    """One bad report is set aside; the others in the mailbox are still read."""
    honest = _report_xml("7").replace(b"hostile-1", b"honest-1")
    _fill_mailbox(factory, _report_xml("1e999"), honest)

    collected = dr.collect(factory, REPORT_ADDRESS, since=NOW - timedelta(days=30))
    assert [r.report_id for r in collected.reports] == ["honest-1"]
    assert collected.reports[0].records[0].count == 7
    assert collected.messages == 2 and collected.unusable == 1


@pytest.mark.parametrize("text", ["inf", "-inf", "Infinity", "-1e999", "9" * 400])
def test_2e_any_count_that_reads_as_infinity_makes_the_report_unusable(text: str) -> None:
    with pytest.raises(dr.ReportError, match="count out of range"):
        dr.parse_report(_report_xml(text))


def test_2f_control_nesting_up_to_the_limit_is_read_and_one_level_more_is_refused() -> None:
    """An ordinary report is untouched; one with an extension chain as deep as the limit allows
    (the root is level 1) still reads; a single level more is refused."""

    def nested(levels: int) -> bytes:
        return _with_chain(_report_xml("3"), b"<x>" * (levels - 1) + b"</x>" * (levels - 1))

    assert dr.parse_report(_report_xml("3")).records[0].count == 3
    assert dr.parse_report(nested(dr.MAX_XML_DEPTH)).records[0].count == 3
    with pytest.raises(dr.ReportError, match="nested more than"):
        dr.parse_report(nested(dr.MAX_XML_DEPTH + 1))


def test_2g_markup_inside_cdata_comments_and_instructions_neither_adds_nor_hides_depth() -> None:
    """The scan reads markup as the parser does: tags inside a CDATA section, comment or
    processing instruction are not elements (a report may carry them) and cannot cancel real
    ones."""
    levels = dr.MAX_XML_DEPTH * 6
    for inert in (b"<![CDATA[%s]]>", b"<!--%s-->", b"<?x %s?>"):
        report = _with_chain(_report_xml("3"), b"<x>" + inert % (b"<y>" * levels) + b"</x>")
        assert dr.parse_report(report).records[0].count == 3
    for closer in (b"<![CDATA[</x>]]>", b"<!--</x>-->", b"<?x </x>?>"):
        report = _with_chain(_report_xml("3"), (b"<x>" + closer) * levels + b"</x>" * levels)
        with pytest.raises(dr.ReportError, match="nested more than"):
            dr.parse_report(report)


def test_2h_a_bad_byte_ahead_of_a_deep_chain_does_not_open_a_way_round() -> None:
    """The first read stops at the bad byte and the report is then read again as Latin-1: the
    depth is checked on that second reading too."""
    bad = _report_xml("3").replace(b"<feedback>", b"<!-- \xe9 --><feedback>")
    levels = dr.MAX_XML_DEPTH * 3
    assert dr.parse_report(bad).records[0].count == 3  # (the second reading still rescues it)
    with pytest.raises(dr.ReportError, match="nested more than"):
        dr.parse_report(_with_chain(bad, b"<x>" * levels + b"</x>" * levels))


def test_2i_refusing_a_huge_deep_document_costs_a_constant_not_a_tree() -> None:
    """A 7 MB document a million levels deep is refused for under 4 MB, where a tree would take
    some 40 times its size: the scan stops at the limit, so the cost does not grow with the
    input."""
    body = b"<a>" * 1_000_000 + b"x" + b"</a>" * 1_000_000

    gc.collect()
    tracemalloc.start()
    tracemalloc.reset_peak()
    try:
        with pytest.raises(dr.ReportError, match="nested more than"):
            dr._root(body)  # noqa: SLF001 - the same call as 2b
    finally:
        _current, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()

    assert peak < 4_000_000, f"refusing {len(body)} B took {peak / 1e6:.1f} MB"


@pytest.mark.parametrize("text", ["1.7e308", "1e16", "9" * 30, str(dr.MAX_COUNT + 2)])
def test_2j_a_count_above_the_maximum_makes_the_report_unusable(text: str) -> None:
    """A finite count too big to be real is refused like an infinite one (MAX_COUNT + 2 is the
    first value above the maximum that float() can hold as written)."""
    with pytest.raises(dr.ReportError, match="count out of range"):
        dr.parse_report(_report_xml(text))


def test_2k_two_records_of_1_7e308_are_refused_and_the_digest_still_comes_out(
    factory: sessionmaker[Session],
) -> None:
    """Two such counts used to add up past what float() holds, and render_text then raised
    OverflowError; the report is now set aside and the digest of the others is made."""
    honest = _report_xml("7").replace(b"hostile-1", b"honest-1")
    _fill_mailbox(factory, _with_two_records(_report_xml("1.7e308")), honest)

    collected = dr.collect(factory, REPORT_ADDRESS, since=NOW - timedelta(days=30))
    assert [r.report_id for r in collected.reports] == ["honest-1"] and collected.unusable == 1
    summary = dr.summarize(collected.reports, days=1, now=datetime.fromtimestamp(2500, UTC))
    assert "7 messages" in dr.render_text(summary)  # (the reports in this file are dated 1970)
    assert dr.to_json(summary)["messages"] == 7


def test_2l_an_unknown_encoding_declaration_is_read_again_and_collected(
    factory: sessionmaker[Session],
) -> None:
    """An encoding name Python does not know raised LookupError out of the parser, past
    parse_report and collect; it is now one more wrong declaration, read again without it."""
    unknown = _declared(_report_xml("3").replace(b"hostile-1", b"unknown-1"), "no-such-codec")
    assert dr.parse_report(unknown).records[0].count == 3

    _fill_mailbox(factory, unknown)
    collected = dr.collect(factory, REPORT_ADDRESS, since=NOW - timedelta(days=30))
    assert [r.report_id for r in collected.reports] == ["unknown-1"] and collected.unusable == 0


def test_2m_an_unknown_encoding_declaration_hides_neither_a_bad_document_nor_a_deep_one() -> None:
    """The second reading still refuses what it cannot read, and still checks the depth. A
    declaration twice over reaches the second reading with the second one in front: that must
    be refused too, not escape."""
    declaration = b'<?xml version="1.0" encoding="no-such-codec"?>'
    with pytest.raises(dr.ReportError, match="not well-formed"):
        dr.parse_report(declaration + b"<feedback>")  # (never closed)
    levels = dr.MAX_XML_DEPTH * 3
    with pytest.raises(dr.ReportError, match="nested more than"):
        dr.parse_report(declaration + b"<a>" * levels + b"</a>" * levels)
    with pytest.raises(dr.ReportError, match="not well-formed"):
        dr.parse_report(declaration * 2 + b"<feedback/>")


@pytest.mark.parametrize("encoding", ["ISO-8859-1", "windows-1252"])
def test_2n_control_a_valid_declared_encoding_is_read_as_before(encoding: str) -> None:
    """Control for 2l: ISO-8859-1 is expat's own, windows-1252 goes through the very lookup that
    refuses an unknown name; both still decode as declared."""
    document = _declared(_report_xml("3"), encoding)
    document = document.replace(b"evil.example", "Société".encode(encoding))
    assert dr.parse_report(document).org == "Société"
