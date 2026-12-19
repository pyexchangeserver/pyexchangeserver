"""The Domains panel's pages (htpy). A domain name, a DNS answer and every other text from outside
go in as children or attribute values, so htpy escapes them; nothing here builds markup from text.

The wording is for someone setting up DNS for the first time: each record says what it does and
what to do next, and nothing here assumes the reader knows what an MX or a selector is."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from zoneinfo import ZoneInfo

from htpy import (
    Element,
    Node,
    a,
    div,
    form,
    h1,
    h2,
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

from ....adminops import dnscheck as dc
from ...core.components.dnsmatrix import record_card
from ...core.dates import long_date
from .domains_model import DomainRow, Inputs
from .ui import banner, csrf, submit, text_field
from .views import page_head

DOMAINS_PATH = "/admin/domains"
POLL_SECONDS = 5


def domain_path(domain_id: int, tail: str = "") -> str:
    return f"{DOMAINS_PATH}/{domain_id}{tail}"


def status_words(row: DomainRow) -> str:
    if not row.has_key:
        return "No signing key yet"
    if row.checks is None:
        return "DNS not checked yet - open the domain to check it"
    right, needed = row.checks
    if right >= needed:
        return "DNS is all correct"
    return f"DNS: {right} of {needed} records correct"


def list_content(
    *,
    rows: Sequence[DomainRow],
    csrf_token: str,
    zone: ZoneInfo,
    clock: str,
    notice: str | None = None,
    error: str | None = None,
    typed: str = "",
) -> Element:
    def checked(row: DomainRow) -> str:
        return long_date(row.checked_at, zone, clock=clock) if row.checked_at else "never"

    return div(".admin-page")[
        page_head(
            "Domains",
            "The domains this server sends and receives mail for, and what each one needs in DNS.",
        ),
        banner(notice),
        banner(error, error=True),
        div(".admin-card")[
            table(".admin-table.admin-directory")[
                thead[
                    tr[
                        th["Domain"],
                        th["Status"],
                        th["Addresses"],
                        th["Last checked"],
                    ]
                ],
                tbody[
                    [
                        tr[
                            td(".admin-cell-main")[
                                a(href=domain_path(row.id))[row.name],
                                span(".admin-badges")[
                                    span(".admin-badge")["Main domain"] if row.is_primary else None
                                ],
                            ],
                            td(data_label="Status")[status_words(row)],
                            td(data_label="Addresses")[str(row.addresses)],
                            td(data_label="Last checked")[checked(row)],
                        ]
                        for row in rows
                    ]
                ],
            ]
            if rows
            else p["No domains yet. Add the first one below."],
        ],
        form(".admin-card.admin-form", method="post", action=DOMAINS_PATH)[
            h2["Add a domain"],
            csrf(csrf_token),
            text_field(
                "name",
                "Domain name",
                typed,
                hint=(
                    "Like example.com. A signing key (DKIM) is made for it now, and mail sent "
                    "from it is signed from the next message on. Then open the domain to see "
                    "which DNS records to publish."
                ),
                required=True,
                maxlength=253,
            ),
            div(".admin-actions")[submit("Add the domain", primary=True)],
        ],
    ]


def matrix_placeholder(domain_id: int) -> Element:
    """What the page holds until the first check comes back (htmx asks for the matrix on load)."""
    return div(
        "#dns-matrix.dns-matrix",
        hx_get=domain_path(domain_id, "/matrix"),
        hx_trigger="load",
        hx_swap="outerHTML",
    )[p(".admin-hint")["Checking the DNS records..."]]


def _ready_cells_ok(result: dc.RecordResult | None) -> bool:
    """The rotation gate: the authoritative server and every public resolver show the new key."""
    if result is None or result.verdict != dc.OK:
        return False
    return any(c.authoritative for c in result.cells) and all(
        c.status == "ok" for c in result.cells
    )


def rotation_ready(result: dc.RecordResult | None) -> bool:
    return _ready_cells_ok(result)


def _key_facts(inputs: Inputs) -> Node:
    return p(".admin-hint")[
        "Signing with the key named ",
        strong[inputs.selector],
        ". Other mail systems look the key up under that name in this domain's DNS.",
    ]


def make_key_form(domain_id: int, csrf_token: str) -> Element:
    return form(".admin-form", method="post", action=domain_path(domain_id, "/dkim/make"))[
        csrf(csrf_token),
        p["This domain has no signing key yet, so its mail leaves unsigned."],
        submit("Make the signing key", primary=True),
    ]


def rotation_fragment(
    *,
    inputs: Inputs,
    csrf_token: str,
    result: dc.RecordResult | None,
    error: str | None = None,
) -> Element:
    """The staged-rotation card: the new key's record, the checks, and the switch that waits for
    them. It polls itself until the checks pass."""
    ready = rotation_ready(result)
    attrs: dict[str, str] = {}
    if not ready:
        attrs = {
            "hx_get": domain_path(inputs.id, "/rotation"),
            "hx_trigger": f"every {POLL_SECONDS}s",
            "hx_swap": "outerHTML",
        }
    return div("#dkim-rotation.dkim-rotation", {"aria-live": "polite"}, **attrs)[
        banner(error, error=True),
        ol(".dkim-stages")[
            li["A new key was made, named ", strong[inputs.next_selector], "."],
            li[
                "Publish its record in your DNS (below). Keep the old record: mail already on "
                "its way is still checked against it."
            ],
            li[
                "This page checks the DNS host and the big public resolvers. The switch unlocks "
                "when all of them show the new key."
            ],
            li["Switch: from the next message on, mail is signed with the new key."],
            li["A few days later, remove the old record from your DNS."],
        ],
        record_card(result) if result is not None else p(".admin-hint")["Checking..."],
        form(method="post", action=domain_path(inputs.id, "/dkim/switch"))[
            csrf(csrf_token),
            span(".admin-hint")["Everything shows the new key. You can switch now."]
            if ready
            else span(".admin-hint")["Waiting for the new key to show everywhere."],
            submit("Switch to the new key", primary=True, disabled=not ready),
        ],
        form(method="post", action=domain_path(inputs.id, "/dkim/cancel"))[
            csrf(csrf_token),
            submit("Give up this rotation"),
        ],
    ]


def dkim_section(
    *, inputs: Inputs, csrf_token: str, suggested: str, typed: str = "", error: str | None = None
) -> Element:
    if not (inputs.selector and inputs.key_path):
        return div(".admin-card")[h2["Signing key (DKIM)"], make_key_form(inputs.id, csrf_token)]
    if inputs.next_selector:
        body: Node = div(
            "#dkim-rotation",
            hx_get=domain_path(inputs.id, "/rotation"),
            hx_trigger="load",
            hx_swap="outerHTML",
        )[p(".admin-hint")["Checking the new key..."]]
    else:
        body = form(".admin-form", method="post", action=domain_path(inputs.id, "/dkim/stage"))[
            csrf(csrf_token),
            p(".admin-hint")[
                "Changing the signing key is done in steps so no mail is ever unsigned: a new "
                "key is made, you publish it, the page checks it, and only then does signing "
                "switch to it."
            ],
            text_field(
                "selector",
                "Name for the new key",
                typed or suggested,
                hint="Letters, digits and dashes. It must differ from the current name.",
                maxlength=63,
            ),
            submit("Start a key change"),
        ]
    return div(".admin-card")[
        h2["Signing key (DKIM)"], _key_facts(inputs), banner(error, error=True), body
    ]


def remove_section(inputs: Inputs, csrf_token: str, error: str | None = None) -> Element:
    return form(
        ".admin-card.admin-danger.admin-form",
        method="post",
        action=domain_path(inputs.id, "/remove"),
    )[
        h3["Remove this domain"],
        csrf(csrf_token),
        banner(error, error=True),
        p(".admin-hint")[
            "Only possible when no address uses the domain. Its signing key is deleted and the "
            "other admins are told. Type the domain's name to confirm."
        ]
        if inputs.addresses == 0 and not inputs.is_primary
        else p(".admin-hint")[
            f"{inputs.addresses} address(es) use this domain." if inputs.addresses else "",
            " This is the main domain." if inputs.is_primary else "",
            " It cannot be removed while that is so.",
        ],
        text_field("confirm_name", "Domain name", "", maxlength=253),
        submit("Remove the domain", danger=True),
    ]


def detail_content(
    *,
    inputs: Inputs,
    csrf_token: str,
    notice: str | None = None,
    error: str | None = None,
    suggested_selector: str = "",
    typed_selector: str = "",
    sections: Sequence[Node] = (),
    remove_error: str | None = None,
    dkim_error: str | None = None,
) -> Element:
    has_key = bool(inputs.selector and inputs.key_path)
    return div(".admin-page")[
        div(".admin-head")[
            a(".admin-back", href=DOMAINS_PATH)["All domains"],
            h1[
                strong[inputs.name],
                span(".admin-badges")[
                    span(".admin-badge")["Main domain"] if inputs.is_primary else None
                ],
            ],
            p(".admin-lead")[
                "Publish these records where the domain's DNS is managed (your registrar or DNS "
                "host). Everything is checked live against public DNS."
            ],
        ],
        banner(notice),
        banner(error, error=True),
        div(".admin-tabs.admin-jump")[
            a(".admin-tab", href="#domain-records")["DNS records"],
            a(".admin-tab", href="#domain-signing")["Signing key"],
            a(".admin-tab", href="#domain-tests")["Mail tests and reports"] if sections else None,
        ],
        div("#domain-records.admin-card")[
            h2["DNS records"],
            matrix_placeholder(inputs.id)
            if has_key
            else p["Make the signing key first (below): the records depend on it."],
        ],
        div("#domain-signing")[
            dkim_section(
                inputs=inputs,
                csrf_token=csrf_token,
                suggested=suggested_selector,
                typed=typed_selector,
                error=dkim_error,
            ),
        ],
        div("#domain-tests.admin-domain-tests")[sections] if sections else None,
        remove_section(inputs, csrf_token, remove_error),
    ]


def suggested_selector(now: datetime, current: str) -> str:
    """A new key name nobody has used: the year and month, with a letter if that is taken."""
    base = f"k{now:%Y%m}"
    if base != current:
        return base
    return base + "b"
