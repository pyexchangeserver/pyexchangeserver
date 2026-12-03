"""The DNS matrix: one card per record, what it must say, what each resolver answered.

A pure function of the :mod:`pyexchangeserver.adminops.dnscheck` dataclasses (no request, no
session, no clock), so the first-run wizard and the admin Domains panel render the same thing.
Everything that came from DNS is untrusted text; htpy escapes it, and nothing here builds markup
from a string. No inline style, no inline script: buttons carry ``data-copy`` for ``js/copy.js``.
"""

from __future__ import annotations

from htpy import Element, Node, a, button, div, h3, li, p, span, strong, ul

from ....adminops import dnscheck as dc

#: The words of each verdict (the card's badge), and its CSS modifier.
VERDICT_TEXT = {
    dc.OK: "Correct",
    dc.PROPAGATING: "Spreading",
    dc.WRONG: "Wrong",
    dc.MISSING: "Not there yet",
    dc.UNKNOWN: "Could not check",
}
CELL_TEXT = {"ok": "right", "wrong": "wrong", "missing": "not found", "unknown": "no answer"}
RTYPE_TITLE = {
    "mx": "Mail delivery (MX)",
    "spf": "Who may send (SPF)",
    "dkim": "Signature key (DKIM)",
    "dmarc": "Policy (DMARC)",
    "autodiscover": "Autodiscover",
}

MAX_SHOWN_VALUE = 512

#: What to do next, said once under a card that is not right yet (the diagnoses are more specific).
NEXT_STEP = {
    dc.MISSING: "Add this record where your domain's DNS is managed, using the name and value "
    "above. It can take a few minutes to show up.",
    dc.WRONG: "Change the record at your DNS host so that it says exactly what the value above "
    "says, then wait a few minutes.",
    dc.UNKNOWN: "The check got no answer this time. It tries again by itself; if it keeps "
    "failing, check that the domain's name servers are working.",
}


def verdict_class(verdict: str) -> str:
    return f"dns-verdict dns-{verdict}"


def copy_button(value: str, label: str = "Copy") -> Element:
    return button(".button.button-small.copy-button", type="button", data_copy=value)[label]


def _verdict_words(result: dc.RecordResult) -> str:
    if result.publish_last and result.verdict != dc.OK:
        return "Publish this last"
    return VERDICT_TEXT.get(result.verdict, result.verdict)


def _title(rec: dc.ExpectedRecord) -> str:
    return RTYPE_TITLE.get(rec.kind, f"{rec.rtype} record") + (
        "" if rec.required else " (optional)"
    )


def _cells(result: dc.RecordResult) -> Element | None:
    if not result.cells:
        return None
    return ul(".dns-cells")[
        [
            li(f".dns-cell.dns-cell-{cell.status}")[
                span(".dns-cell-who")[cell.resolver],
                " ",
                span(".dns-cell-what")[CELL_TEXT.get(cell.status, cell.status)],
                (
                    span(".dns-cell-value")[" ", " | ".join(cell.values)[:MAX_SHOWN_VALUE]]
                    if cell.values and cell.status != "ok"
                    else None
                ),
            ]
            for cell in result.cells
        ]
    ]


def _diagnoses(result: dc.RecordResult) -> Element | None:
    if not result.diagnoses:
        return None
    return ul(".dns-diagnoses")[
        [li(f".dns-diagnosis.dns-{d.severity}")[d.text] for d in result.diagnoses]
    ]


def record_card(result: dc.RecordResult) -> Element:
    rec = result.expected
    verdict = result.verdict
    shown = rec.value
    return div(f".dns-record.dns-record-{verdict}", data_record=rec.key)[
        div(".dns-record-head")[
            h3[_title(rec)],
            span(class_=verdict_class(verdict))[_verdict_words(result)],
        ],
        p(".dns-why")[rec.why],
        div(".dns-fields")[
            div(".dns-field")[
                span(".dns-label")["Type"],
                span(".dns-value")[rec.rtype],
            ],
            div(".dns-field")[
                span(".dns-label")["Name"],
                span(".dns-value.dns-mono")[rec.name],
                copy_button(rec.name),
            ],
            div(".dns-field")[
                span(".dns-label")["Value"],
                span(".dns-value.dns-mono")[shown],
                copy_button(shown),
            ],
        ],
        p(".dns-ttl")[f"The old answer can stay for another {_ttl(result.ttl_left)}."]
        if verdict == dc.PROPAGATING and result.ttl_left
        else None,
        p(".dns-next")[NEXT_STEP[verdict]] if verdict in NEXT_STEP else None,
        _diagnoses(result),
        _cells(result),
    ]


def _ttl(seconds: int | None) -> str:
    if not seconds:
        return "a short while"
    if seconds >= 3600:
        return f"{seconds // 3600} h"
    if seconds >= 60:
        return f"{seconds // 60} min"
    return f"{seconds} s"


def provider_note(report: dc.DomainReport) -> Node:
    hint = report.provider
    if hint is None:
        return None
    return div(".dns-provider")[
        strong[f"Your DNS is at {hint.name}. "],
        hint.host_field,
        " ",
        hint.long_values,
    ]


def summary_line(report: dc.DomainReport) -> str:
    required = [r for r in report.records if r.expected.required]
    right = sum(1 for r in required if r.verdict == dc.OK)
    return f"{right} of {len(required)} records are correct."


def dns_matrix(
    report: dc.DomainReport,
    *,
    poll_url: str | None = None,
    zone_url: str | None = None,
    poll_seconds: int = 5,
) -> Element:
    """The whole matrix. With ``poll_url`` it refreshes itself (htmx) until nothing is left to
    wait for, then stops by rendering without the trigger."""
    polling = poll_url is not None and not report.settled
    attrs: dict[str, str] = {}
    if polling and poll_url:
        attrs = {
            "hx_get": poll_url,
            "hx_trigger": f"every {poll_seconds}s",
            "hx_swap": "outerHTML",
        }
    return div("#dns-matrix.dns-matrix", {"aria-live": "polite"}, **attrs)[
        div(".dns-summary")[
            strong[summary_line(report)],
            " ",
            span(".dns-waiting")["Checking again every few seconds."] if polling else None,
        ],
        provider_note(report),
        div(".dns-records")[[record_card(r) for r in report.records]],
        div(".dns-actions")[
            a(".button", href=zone_url, download="zone.txt")["Download as a zone file"]
            if zone_url
            else None,
        ],
    ]
