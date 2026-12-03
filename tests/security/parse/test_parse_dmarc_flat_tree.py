"""A mailed DMARC report cannot build a huge flat XML tree (delivery-rules-5).

The earlier fix bounded nesting depth only. A shallow document of up to ``MAX_XML_BYTES`` of tiny
elements was still parsed into a whole ElementTree (about 23 times its size in memory) before
``parse_report`` looked at anything, and anyone can mail ``dmarc-reports@``. Now the document is
refused, in the pass that already counts depth, when it holds more than ``MAX_XML_ELEMENTS``
elements; and one message may not expand to more than ``MAX_MESSAGE_XML_BYTES`` of XML in all.
"""

from __future__ import annotations

import gc
import tracemalloc
from email.message import EmailMessage

import pytest

from pyexchangeserver import dmarc_reports as dr

HEAD = (
    b'<?xml version="1.0"?><feedback><report_metadata><org_name>r.example</org_name>'
    b"<email>a@r.example</email><report_id>1</report_id><date_range><begin>1000</begin>"
    b"<end>2000</end></date_range></report_metadata><policy_published><domain>example.org"
    b"</domain><p>none</p></policy_published>"
)
RECORD = (
    b"<record><row><source_ip>203.0.113.9</source_ip><count>1</count><policy_evaluated>"
    b"<disposition>none</disposition><dkim>fail</dkim><spf>fail</spf></policy_evaluated></row>"
    b"<identifiers><header_from>example.org</header_from></identifiers></record>"
)


def test_a_flat_document_of_tiny_elements_is_refused_before_a_tree_is_built() -> None:
    document = HEAD + b"<a/>" * (dr.MAX_XML_ELEMENTS + 1) + b"</feedback>"
    gc.collect()
    tracemalloc.start()
    try:
        with pytest.raises(dr.ReportError):
            dr.parse_report(document)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    # a tree of this many elements would be tens of MiB; the counting pass builds none
    assert peak < 4 * len(document)


def test_a_report_of_a_few_thousand_records_is_still_read() -> None:
    document = HEAD + RECORD * 3000 + b"</feedback>"
    assert len(dr.parse_report(document).records) == 3000


def test_one_message_may_expand_to_only_so_much_xml(monkeypatch: pytest.MonkeyPatch) -> None:
    document = HEAD + RECORD + b"</feedback>"
    monkeypatch.setattr(dr, "MAX_MESSAGE_XML_BYTES", 2 * len(document) + 10)
    message = EmailMessage()
    message["From"] = "a@r.example"
    message["To"] = "dmarc-reports@example.org"
    message.set_content("note")
    for n in range(4):
        message.add_attachment(
            document, maintype="application", subtype="xml", filename=f"r{n}.xml"
        )
    assert len(list(dr.report_payloads(message.as_bytes()))) == 2
