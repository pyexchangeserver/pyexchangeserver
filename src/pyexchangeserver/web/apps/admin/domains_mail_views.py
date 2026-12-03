"""The mail tests on the domain page (htpy): an address that waits for one test mail, a message
sent out to an address the admin types, and a check that this machine can reach other mail
servers at all.

Every value of a probe's result and of a queue row is untrusted: a word is shown only through the
tables below (an unknown one is shown cleaned, cut and escaped), an address only when it parses as
an IP address, a time only when it parses as a time.
"""

from __future__ import annotations

import ipaddress
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from htpy import Element, Node, dd, div, dl, dt, form, h2, h3, li, p, span, strong, ul

from ....adminops import mailtest
from ....adminops.mailtest import Preflight, TestDelivery
from ....adminops.probes import ProbeView
from ...core.components.dnsmatrix import copy_button
from ...core.dates import long_date
from .domains_model import Inputs
from .domains_views import POLL_SECONDS, domain_path
from .ui import banner, choice, csrf, submit, text_field

#: What a check's answer means, and what to do about it. (A word not here is "unexpected".)
SPF_WORDS: dict[str, tuple[str, str]] = {
    "pass": ("Passed", "The server that sent the message is allowed to send for its own domain."),
    "fail": (
        "Failed",
        "The sending server is not allowed by its domain's SPF record. That is the sender's "
        "setting to fix, not this server's.",
    ),
    "softfail": (
        "Suspicious",
        "The sender's domain says this server probably should not send its mail. Ask the "
        "sender to fix their SPF record.",
    ),
    "neutral": ("No opinion", "The sender's SPF record neither allows nor forbids this server."),
    "none": (
        "No result",
        "The sender's domain has no SPF record, or this server is not checking inbound mail "
        "yet (see Settings, inbound checks).",
    ),
    "temperror": (
        "Could not be checked",
        "A DNS problem stopped the check. Try again; if it keeps happening, check this "
        "server's DNS resolver.",
    ),
    "permerror": (
        "Could not be checked",
        "The sender's SPF record is broken. The sender has to fix it.",
    ),
}
DKIM_WORDS: dict[str, tuple[str, str]] = {
    "pass": ("Passed", "The message carried a signature that matches the sender's published key."),
    "fail": (
        "Failed",
        "The signature did not match: the message changed on the way or the sender's key "
        "record is wrong. The sender has to fix it.",
    ),
    "none": (
        "No result",
        "The message was not signed, or this server is not checking inbound mail yet.",
    ),
    "neutral": ("No opinion", "The signature could not be judged."),
    "temperror": ("Could not be checked", "A DNS problem stopped the check. Try again."),
    "permerror": ("Could not be checked", "The sender's key record is broken."),
}
DMARC_WORDS: dict[str, tuple[str, str]] = {
    "pass": ("Passed", "The message agrees with its domain's DMARC policy."),
    "fail": (
        "Failed",
        "Neither SPF nor DKIM lined up with the From address. Send from an account that "
        "signs its mail, or look at the sender's DMARC policy.",
    ),
    "none": (
        "No result",
        "The sender's domain has no DMARC policy, or this server is not checking inbound mail yet.",
    ),
    "temperror": ("Could not be checked", "A DNS problem stopped the check. Try again."),
    "permerror": ("Could not be checked", "The sender's DMARC record is broken."),
}
CHECKS: tuple[tuple[str, str, dict[str, tuple[str, str]]], ...] = (
    ("spf", "SPF (who may send)", SPF_WORDS),
    ("dkim", "DKIM (signature)", DKIM_WORDS),
    ("dmarc", "DMARC (policy)", DMARC_WORDS),
)
GOOD = "pass"


def _word(value: object, table: dict[str, tuple[str, str]]) -> tuple[str, str, str]:
    """``(css state, headline, what it means)`` for an answer from the result."""
    key = value.strip().lower() if isinstance(value, str) else ""
    if key in table:
        headline, meaning = table[key]
        return ("good" if key == GOOD else "note"), headline, meaning
    shown = mailtest.clean(value, 40)
    return (
        "note",
        "An answer this page does not know",
        f"The server recorded: {shown}."
        if shown
        else "The server recorded nothing for this check.",
    )


def source_ip(value: object) -> str | None:
    try:
        return str(ipaddress.ip_address(value)) if isinstance(value, str) else None
    except ValueError:
        return None


def arrival_time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed


def _result_rows(result: dict[str, Any], arrived: datetime, zone: ZoneInfo, clock: str) -> Element:
    ip = source_ip(result.get("source_ip"))
    tls = result.get("tls")
    facts: list[Node] = [
        dt["Arrived"],
        dd[long_date(arrived, zone, clock=clock)],
        dt["From the address"],
        dd[ip or "unknown"],
        dt["Encryption (TLS)"],
        dd[
            "Encrypted: the sending server used TLS."
            if tls is True
            else "Not encrypted: the sending server did not use TLS. Some senders skip it; "
            "if a big provider does too, check this server's certificate."
            if tls is False
            else "Unknown"
        ],
    ]
    for key, title, table in CHECKS:
        state, headline, meaning = _word(result.get(key), table)
        facts += [
            dt[title],
            dd(f".probe-{state}")[strong[headline], ": ", meaning],
        ]
    return dl(".probe-result")[facts]


def probe_card(
    *,
    inputs: Inputs,
    probe: ProbeView | None,
    csrf_token: str,
    zone: ZoneInfo,
    clock: str,
    error: str | None = None,
) -> Element:
    """The inbound test. While a probe is open the card polls itself."""
    attrs: dict[str, str] = {}
    body: list[Node]
    if probe is not None and probe.state == "open":
        attrs = {
            "hx_get": domain_path(inputs.id, "/probe"),
            "hx_trigger": f"every {POLL_SECONDS}s",
            "hx_swap": "outerHTML",
        }
        body = [
            p["Send an email from another account (for instance Gmail) to this address:"],
            div(".probe-address")[span(".dns-mono")[probe.address], copy_button(probe.address)],
            p(".admin-hint")[
                f"It waits until {long_date(probe.expires_at, zone, clock=clock)} for one "
                "message. This page updates by itself when it arrives. The message is not "
                "kept."
            ],
        ]
    elif probe is not None and probe.state == "received" and probe.received_at is not None:
        arrived = arrival_time(probe.result.get("received_at")) or probe.received_at
        body = [
            p["A test message arrived."],
            _result_rows(probe.result, arrived, zone, clock),
            _open_form(inputs.id, csrf_token, "Test again"),
        ]
    else:
        body = [
            p(".admin-hint")["The test address has expired. Open a new one."]
            if probe is not None
            else p["Check that mail from outside reaches this domain."],
            _open_form(inputs.id, csrf_token, "Open a test address"),
        ]
    return div("#probe-card.probe-card", {"aria-live": "polite"}, **attrs)[
        h3["Receiving: a test mail to this domain"],
        banner(error, error=True),
        body,
    ]


def _open_form(domain_id: int, csrf_token: str, label: str) -> Element:
    return form(method="post", action=domain_path(domain_id, "/probe"))[
        csrf(csrf_token), submit(label)
    ]


WAITING = "Waiting to be sent. This usually takes a few seconds."


def delivery_fragment(inputs: Inputs, delivery: TestDelivery) -> Element:
    """The follower of one outbound test: polls until delivered or failed."""
    attrs: dict[str, str] = {}
    if delivery.state == "waiting":
        attrs = {
            "hx_get": domain_path(inputs.id, f"/send-test/{delivery.id}"),
            "hx_trigger": f"every {POLL_SECONDS}s",
            "hx_swap": "outerHTML",
        }
        message: Node = [
            WAITING,
            f" It has been tried {delivery.attempts} time(s); the last answer was: "
            f"{delivery.detail}"
            if delivery.attempts and delivery.detail
            else None,
        ]
        css = "waiting"
    elif delivery.state == "delivered":
        message = (
            f"Delivered: {delivery.recipient}'s mail server accepted the message. Look in "
            "that inbox (and in the spam folder). If it is in spam, check the DNS records above."
        )
        css = "good"
    else:
        message = [
            f"Failed: the message to {delivery.recipient} could not be delivered.",
            f" The server said: {delivery.detail}" if delivery.detail else None,
            " If it says the connection timed out or was refused, this machine's provider "
            "probably blocks port 25 (see the check below).",
        ]
        css = "failed"
    return div(f"#outbound-result.probe-{css}", {"aria-live": "polite"}, **attrs)[message]


def outbound_card(
    *,
    inputs: Inputs,
    csrf_token: str,
    admin_address: str,
    followed: TestDelivery | None,
    error: str | None = None,
    typed: str = "",
) -> Element:
    own_domain = admin_address.rpartition("@")[2].lower() == inputs.name
    choices = [("postmaster", f"postmaster@{inputs.name}")]
    if own_domain:
        choices.append(("me", admin_address))
    return form(
        "#outbound-card.probe-card",
        method="post",
        action=domain_path(inputs.id, "/send-test"),
    )[
        h3["Sending: a test mail out of this domain"],
        banner(error, error=True),
        p(".admin-hint")[
            "Sends one short message to an address you type, the way your own mail leaves. "
            f"At most {mailtest.LIMIT_PER_HOUR} an hour."
        ],
        csrf(csrf_token),
        text_field(
            "to", "Send it to", typed, kind="email", required=True, maxlength=mailtest.MAX_ADDRESS
        ),
        choice("sender", "Send it from", choices, "postmaster"),
        submit("Send the test"),
        delivery_fragment(inputs, followed) if followed is not None else None,
    ]


def preflight_card(
    *, inputs: Inputs, csrf_token: str, result: Preflight | None, error: str | None = None
) -> Element:
    outcome: Node = None
    if result is not None and result.reached:
        outcome = p(".probe-good")[
            f"This machine reached {result.host} on port 25",
            f' and it greeted us: "{result.banner}".' if result.banner else ".",
            " Outgoing mail can leave.",
        ]
    elif result is not None:
        outcome = p(".probe-failed")[
            "This machine could not open a connection to a public mail server on port 25. ",
            f"({result.reason}) " if result.reason else None,
            "Many hosting providers block outgoing port 25 until you ask them to open it. "
            "Until then mail to other domains cannot leave this server.",
        ]
    return form(
        "#preflight-card.probe-card",
        method="post",
        action=domain_path(inputs.id, "/preflight"),
    )[
        h3["Can mail leave this machine?"],
        banner(error, error=True),
        p(".admin-hint")[
            "Connects to a big provider's mail server on port 25 and listens for its greeting."
        ],
        csrf(csrf_token),
        submit("Check outgoing port 25"),
        outcome,
    ]


def mail_tests_section(*cards: Node) -> Element:
    return div(".admin-card")[
        h2["Mail tests"],
        p(".admin-hint")[
            "Do these once DNS looks right. Receiving first, then sending, then the port check "
            "if sending fails."
        ],
        ul(".probe-list")[[li[card] for card in cards]],
    ]
