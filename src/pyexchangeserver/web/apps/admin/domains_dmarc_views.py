"""The DMARC reports card of the domain page (htpy).

A DMARC report is XML written by other organisations: every field of it (the organisation's name,
a source address and the name it resolves to, the From domain, a reason) is text a stranger chose.
Counts are numbers; an address is shown only if it parses as one; every other string is cleaned,
cut and handed to htpy as a child, which escapes it. The lists are cut too, so a report with
thousands of sources cannot make a page of thousands of rows.
"""

from __future__ import annotations

import ipaddress

from htpy import (
    Element,
    Node,
    a,
    div,
    form,
    h3,
    li,
    ol,
    p,
    span,
    strong,
    table,
    tbody,
    td,
    th,
    thead,
    tr,
)

from ....adminops import dmarcpanel as dr
from ....adminops.mailtest import clean
from ...core.components.dnsmatrix import copy_button
from .domains_model import Inputs
from .domains_views import domain_path
from .ui import banner, csrf, submit

DAYS_CHOICES = (7, 30)
MAX_REPORTERS = 20
MAX_SOURCES = 20
MAX_TEXT = 80

mailbox_address = dr.mailbox_address


def dmarc_value(domain: str) -> str:
    return f"v=DMARC1; p=none; rua=mailto:{mailbox_address(domain)}"


def percent(part: int, whole: int) -> str:
    return f"{100.0 * part / whole:.0f}%" if whole else "none yet"


def shown_ip(value: str) -> str:
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        return clean(value, 45)


def placeholder(inputs: Inputs, days: int) -> Element:
    return div(
        "#dmarc-card.dmarc-card",
        hx_get=f"{domain_path(inputs.id, '/dmarc')}?days={days}",
        hx_trigger="load",
        hx_swap="outerHTML",
    )[h3["DMARC reports"], p(".admin-hint")["Reading the reports..."]]


def no_mailbox_card(*, inputs: Inputs, csrf_token: str, error: str | None = None) -> Element:
    address = mailbox_address(inputs.name)
    return div("#dmarc-card.dmarc-card")[
        h3["DMARC reports"],
        banner(error, error=True),
        p[
            "Big mail providers send a daily summary of the mail they saw claiming to be from "
            "your domain. It shows who is sending as you, and whether it passes. They are sent "
            "to a mailbox you choose. There is none yet."
        ],
        ol[
            li[
                "Make the mailbox ",
                strong[address],
                " (it only receives mail; nobody signs in to it). The button below does it, "
                "or run ",
                span(".dns-mono")[f"pyexchange-admin add-user {address} --no-login"],
                ".",
            ],
            li[
                "In your DNS, make the _dmarc record say:",
                div(".dns-field")[
                    span(".dns-value.dns-mono")[dmarc_value(inputs.name)],
                    copy_button(dmarc_value(inputs.name)),
                ],
            ],
            li["Wait a day or two. The first reports show up here."],
        ],
        form(method="post", action=domain_path(inputs.id, "/dmarc/create"))[
            csrf(csrf_token), submit(f"Make the mailbox {address}", primary=True)
        ],
    ]


def _policy_words(policy: dr.Policy | None) -> str:
    if policy is None:
        return ""
    word = clean(policy.p, 20).lower()
    meaning = {
        "none": "monitoring only: nothing is blocked yet",
        "quarantine": "mail that fails goes to spam",
        "reject": "mail that fails is refused",
    }.get(word)
    if meaning is None:
        return f"The policy receivers saw is {word or 'not stated'}."
    return f"The policy receivers saw is p={word}: {meaning}."


def _source_row(org: str, source: dr.Source) -> Element:
    names = ", ".join(sorted(clean(n, MAX_TEXT) for n in source.header_from)[:3]) or "-"
    dkim_d = ", ".join(sorted(clean(n, MAX_TEXT) for n in source.dkim_domains)[:3]) or "none"
    return tr[
        td[
            span(".dns-mono")[shown_ip(source.ip)],
            span(".admin-hint")[f" ({clean(source.rdns, MAX_TEXT)})"] if source.rdns else None,
        ],
        td[str(int(source.failed))],
        td[clean(org, MAX_TEXT)],
        td[names],
        td[dkim_d],
    ]


def _attention(failing: list[tuple[str, dr.Source]]) -> Node:
    if not failing:
        return p(".probe-good")["Every reported message passed DMARC."]
    return div(".dmarc-failing")[
        p(".probe-failed")[
            strong["Some mail claiming to be from this domain failed DMARC. "],
            "Look at each address below. If you recognise it as yours (a newsletter service, a "
            "scanner, another server), add it to your SPF record or set it up to sign with "
            "DKIM. If you do not recognise it, someone is sending as you; once the genuine "
            "mail all passes, change the policy to p=quarantine and then p=reject to stop them.",
        ],
        div(".admin-table-scroll")[
            table(".admin-table")[
                thead[
                    tr[
                        th["Sent from"],
                        th["Failed"],
                        th["Seen by"],
                        th["Claimed From"],
                        th["Signed by"],
                    ]
                ],
                tbody[[_source_row(org, s) for org, s in failing[:MAX_SOURCES]]],
            ]
        ],
        p(".admin-hint")[f"The {MAX_SOURCES} biggest are shown."]
        if len(failing) > MAX_SOURCES
        else None,
    ]


def report_card(
    *,
    inputs: Inputs,
    summary: dr.Summary,
    mailbox: str,
    days: int,
    unusable: int,
) -> Element:
    passed, spf, dkim = summary.aligned
    return div("#dmarc-card.dmarc-card")[
        h3["DMARC reports"],
        p(".admin-hint")[
            f"From the mailbox {clean(mailbox, 200)}, the last {days} days. ",
            *[
                a(href=f"{domain_path(inputs.id)}?days={n}#dmarc-card")[f"Last {n} days"]
                for n in DAYS_CHOICES
                if n != days
            ],
        ],
        p[
            f"{summary.reports} report(s) from {len(summary.reporters)} organisation(s), "
            f"{summary.messages} message(s). "
            + (
                f"{percent(passed, summary.messages)} passed DMARC "
                f"(SPF lined up for {percent(spf, summary.messages)}, "
                f"DKIM for {percent(dkim, summary.messages)})."
                if summary.messages
                else ""
            )
        ],
        p(".admin-hint")[_policy_words(summary.policy)] if summary.policy else None,
        p(".admin-hint")[
            "No reports in this period yet. They come from providers that support DMARC, about "
            "a day after they see mail from you. Check that the _dmarc record says: ",
            span(".dns-mono")[dmarc_value(inputs.name)],
        ]
        if not summary.reports
        else None,
        _attention(summary.failing_sources()) if summary.reports else None,
        div(".dmarc-reporters")[
            p(".admin-hint")[
                "Reports came from: "
                + ", ".join(clean(r.org, MAX_TEXT) for r in summary.reporters[:MAX_REPORTERS])
            ]
        ]
        if summary.reporters
        else None,
        p(".admin-hint")[f"{unusable} attachment(s) could not be read as reports."]
        if unusable
        else None,
        a(".button", href=f"{domain_path(inputs.id, '/dmarc.txt')}?days={days}")[
            "Download as text (the same as the command line)"
        ],
    ]
