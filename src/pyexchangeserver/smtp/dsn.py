"""Non-delivery reports ([RFC 3464] delivery status notifications).

Builds the ``multipart/report; report-type=delivery-status`` NDR the outbound
relay delivers into the *sender's* Inbox when a queued message permanently
fails (a synchronous 5xx from the smarthost, or retry exhaustion). The three
parts are the [RFC 3462] ones: a human-readable explanation (7-bit text, quoted-
printable only when it must carry non-ASCII), the machine-readable
``message/delivery-status`` ([RFC 3464] section 2: the per-message fields, then
one block per failed recipient) and the original's headers as
``text/rfc822-headers``. Loop safety: a DSN is local-delivery only (never queued for
relay), is stamped
``Auto-Submitted: auto-replied`` with null-reverse-path semantics
(``Return-Path: <>`` — [RFC 3464] §2 requires DSNs be sent with an empty
envelope sender), and is never generated *for* a message that is itself a
report or auto-submitted ([RFC 3834] §2), so bounces cannot bounce.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import UTC, datetime
from email.charset import QP, Charset
from email.header import decode_header, make_header
from email.message import Message
from email.mime.multipart import MIMEMultipart
from email.mime.nonmultipart import MIMENonMultipart
from email.utils import format_datetime, make_msgid

from ..content.headerguard import COMPAT32_POLICY, parse_headers
from ..content.headers import header_block
from ..content.mime import header_section

#: An [RFC 3463] enhanced status code (class.subject.detail) in a diagnostic.
_ENHANCED_STATUS = re.compile(r"\b([245])\.\d{1,3}\.\d{1,3}\b")
#: A bare [RFC 5321] 3-digit reply code (bounded so 5.1.8 never matches as 518).
_SMTP_CODE = re.compile(r"(?<![\d.])([245])\d\d(?![\d.])")


def _status_code(diagnostic: str | None) -> str:
    """The Status field ([RFC 3464] §2.3.4) for a *failed* recipient.

    Action is always ``failed`` here (DSNs are only generated on the FAILED
    transition), so the class must be 5: prefer a permanent enhanced code
    found in the diagnostic, then map a bare 55x reply to 5.0.0, and fall
    back to 5.4.7 — "delivery time expired" ([RFC 3463] §3.5), the honest
    verdict when temporary errors exhausted the retry budget.
    """
    if diagnostic:
        enhanced = _ENHANCED_STATUS.search(diagnostic)
        if enhanced is not None and enhanced.group(1) == "5":
            return enhanced.group(0)
        basic = _SMTP_CODE.search(diagnostic)
        if basic is not None and basic.group(1) == "5":
            return "5.0.0"
    return "5.4.7"


def _diag_line(diag: str | None) -> str:
    """A header-safe single line for one recipient's diagnostic.

    A diagnostic may span lines (folded SMTP replies); collapse whitespace and
    fall back to a generic message when the recipient carries none (e.g. a
    transient recipient force-failed on retry-budget exhaustion).
    """
    return " ".join((diag or "delivery attempts exhausted").split())


def _recipient_line(recipient: str) -> str:
    """A recipient address made safe to print in a report: line breaks fold to a space, NUL goes.

    A refused address may be exactly one that held a line break (see
    ``OutboundRelay._attempt``); the report still has to be writable.
    """
    return " ".join(recipient.replace("\x00", "").split())


def _decoded(value: object) -> str:
    """A header value as one line of readable text (RFC 2047 words decoded); "" when it has none."""
    if not value:
        return ""
    try:
        text = str(make_header(decode_header(str(value))))
    except Exception:  # noqa: BLE001 - an undecodable header is printed as it came
        text = str(value)
    return " ".join(text.replace("\x00", "").split())


def _text_part(text: str, subtype: str = "plain") -> MIMENonMultipart:
    """``text`` as a ``text/<subtype>`` part: 7-bit US-ASCII when it is ASCII (what a plain MTA
    sends), UTF-8 quoted-printable when it is not -- never base64, which no one can read in a raw
    view."""
    part = MIMENonMultipart("text", subtype)
    try:
        text.encode("ascii")
    except UnicodeEncodeError:
        charset = Charset("utf-8")
        charset.body_encoding = QP
        part.set_payload(text, charset)
    else:
        part.set_payload(text, Charset("us-ascii"))
    return part


def _original_headers(original_mime: bytes) -> MIMENonMultipart:
    """The original's header block as ``text/rfc822-headers`` ([RFC 3462] section 2: what a report
    returns when it returns headers only -- the body is withheld)."""
    block = header_block(original_mime)[0].decode("utf-8", "replace")
    return _text_part(block.replace("\r\n", "\n").rstrip("\n") + "\n", "rfc822-headers")


def build_dsn(
    original_mime: bytes,
    *,
    sender: str,
    failed: Sequence[tuple[str, str | None]],
    arrival: datetime | None = None,
) -> bytes | None:
    """Build the NDR for ``original_mime``, or None when one must not exist.

    ``failed`` is a list of ``(recipient_address, diagnostic)`` pairs — each
    failed recipient carries its OWN diagnostic, and its Status/
    Diagnostic-Code in the delivery-status part is derived from that
    diagnostic alone, not a single message-wide one. ``arrival`` is when the
    message reached this server for relay (the ``Arrival-Date`` of the report,
    [RFC 3464] section 2.2.3); each recipient block also carries the time of
    the last delivery attempt, which is now.

    Suppression ([RFC 3834] §2 — no automatic responses to automatic mail):
    the failed message is itself a ``multipart/report`` (a bounce of a bounce)
    or carries an ``Auto-Submitted`` header other than ``no``.

    Only the original's header block is read. Everything the report takes from the original is in
    it: the top-level content type and ``Auto-Submitted`` (the suppression), ``Message-ID``,
    ``Subject`` and ``Date`` (the threading and the human part), and the block itself, which the
    last part returns (:func:`_original_headers`) -- never the body, never an attachment. So the
    block alone is parsed (:func:`~pyexchangeserver.content.mime.header_section`): the whole
    message was, a MIME tree built for every part (tens of milliseconds per MiB), to read these.
    The report is byte for byte the one the whole parse gave.
    """
    original = parse_headers(header_section(original_mime), COMPAT32_POLICY)
    if original.get_content_type() == "multipart/report":
        return None
    auto_submitted = original.get("Auto-Submitted")
    if auto_submitted is not None and auto_submitted.strip().lower() != "no":
        return None

    # One entry per mailbox: recipients that differ only in case are one failure, not two.
    first: dict[str, tuple[str, str | None]] = {}
    for recipient, diag in failed:
        first.setdefault(recipient.casefold(), (recipient, diag))
    failed = list(first.values())

    sender = _recipient_line(sender)  # it is printed in headers below
    domain = sender.split("@", 1)[1] if "@" in sender else "localhost"
    now = datetime.now(UTC)

    report = MIMEMultipart("report", report_type="delivery-status")
    report["Subject"] = "Undelivered Mail Returned to Sender"
    report["From"] = f"Mail Delivery System <MAILER-DAEMON@{domain}>"
    report["To"] = sender
    report["Date"] = format_datetime(now)
    report["Message-ID"] = make_msgid(domain=domain)
    # [RFC 3834] §5: mark the notification auto-generated so nothing answers it.
    report["Auto-Submitted"] = "auto-replied"
    # Null reverse-path semantics ([RFC 3464] §2): delivery is local-only, so
    # the empty envelope sender is expressed as the Return-Path header.
    report["Return-Path"] = "<>"
    original_id = original.get("Message-ID")
    if original_id:
        report["In-Reply-To"] = original_id  # thread the NDR under the original

    # Part 1 -- for the person: what failed, to whom, why, and which message it was.
    lines = [
        "This is the mail system at " + domain + ".",
        "",
        "Your message could not be delivered to the following recipients:",
        "",
        *(f"    <{_recipient_line(recipient)}>: {_diag_line(diag)}" for recipient, diag in failed),
        "",
    ]
    subject, sent = _decoded(original.get("Subject")), _decoded(original.get("Date"))
    if subject or sent:
        lines.append("The message that failed:")
        if subject:
            lines.append(f"    Subject: {subject}")
        if sent:
            lines.append(f"    Date: {sent}")
        lines.append("")
    lines += [
        "The message has been given up on and was NOT re-sent.",
        "Its headers are attached below, with a machine-readable account",
        "of what happened to each recipient.",
    ]
    report.attach(_text_part("\n".join(lines) + "\n"))

    # Part 2 -- message/delivery-status: a per-message fields block, then one block per
    # failed recipient ([RFC 3464] §2.1) -- the stdlib generator serializes a
    # list-of-Message payload as blank-line-separated header groups.
    status_part = Message()
    status_part["Content-Type"] = "message/delivery-status"
    per_message = Message()
    per_message["Reporting-MTA"] = f"dns; {domain}"
    if arrival is not None:
        per_message["Arrival-Date"] = format_datetime(arrival)
    blocks: list[Message | str] = [per_message]
    for recipient, diag in failed:
        line = _diag_line(diag)
        per_recipient = Message()
        per_recipient["Final-Recipient"] = f"rfc822; {_recipient_line(recipient)}"
        per_recipient["Action"] = "failed"
        per_recipient["Status"] = _status_code(diag)
        per_recipient["Diagnostic-Code"] = f"smtp; {line}"
        per_recipient["Last-Attempt-Date"] = format_datetime(now)
        blocks.append(per_recipient)
    status_part.set_payload(blocks)
    report.attach(status_part)

    # Part 3 -- the original's headers (the body is not returned, [RFC 3462] section 2).
    report.attach(_original_headers(original_mime))
    return report.as_bytes()
