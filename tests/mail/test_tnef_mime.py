"""The TNEF-expanded MIME (``content/tnefmime.py``): a splice of the stored bytes.

The messages here are written byte by byte so each test controls the line breaks, the header folding
and the boundaries, and can assert that everything outside the replaced part is the original's.
"""

from __future__ import annotations

import base64
from email import message_from_bytes
from email.message import EmailMessage
from email.policy import default as default_policy

import pytest

from pyexchangeserver.content.tnefmime import (
    BodyPlan,
    ExpansionError,
    FileSpec,
    PartPlan,
    expand_mime,
)

TNEF_PAYLOAD = b"\x78\x9f\x3e\x22 pretend tnef stream " + bytes(range(64))
PDF = b"%PDF-1.4 pretend " + bytes(range(200))
TEXT = b"Plain words.\n"

FILES = [
    FileSpec("Quarterly report.pdf", "application/pdf", PDF),
    FileSpec("日本語.txt", "text/plain", TEXT),
]


def _wrap(data: bytes, newline: bytes = b"\r\n") -> bytes:
    encoded = base64.encodebytes(data).replace(b"\n", newline)
    return encoded


def _outlook(
    *,
    newline: bytes = b"\r\n",
    text: bytes = b"",
    tnef_count: int = 1,
    epilogue: bytes = b"",
    extra_header: bytes = b"",
) -> bytes:
    """Outlook's shape: multipart/mixed, a text/plain part, then winmail.dat part(s)."""
    nl = newline
    out = (
        b"Received: from relay.example by mx.example; Tue, 21 Jul 2026 09:30:00 +0000"
        + nl
        + b"DKIM-Signature: v=1; a=rsa-sha256; d=remote.example; s=sel;"
        + nl
        + b"\tbh=abc; b=def"
        + nl
        + extra_header
        + b"From: Olivia Outlook <olivia@remote.example>"
        + nl
        + b"To: user-a@example.org"
        + nl
        + b"Subject: Q3 numbers"
        + nl
        + b"MIME-Version: 1.0"
        + nl
        + b'Content-Type: multipart/mixed; boundary="outer-boundary"'
        + nl
        + nl
        + b"This is a multi-part message."
        + nl
        + b"--outer-boundary"
        + nl
        + b'Content-Type: text/plain; charset="utf-8"'
        + nl
        + nl
        + text
        + nl
    )
    for index in range(tnef_count):
        out += (
            b"--outer-boundary"
            + nl
            + b'Content-Type: application/ms-tnef; name="winmail.dat"'
            + nl
            + b"Content-Transfer-Encoding: base64"
            + nl
            + b'Content-Disposition: attachment; filename="winmail.dat"'
            + nl
            + nl
            + _wrap(TNEF_PAYLOAD + bytes([index]), nl)
        )
    return out + b"--outer-boundary--" + nl + epilogue


#: What :func:`_outlook` puts in its winmail.dat parts: the payload plus one byte per part index.
TNEF_SIZE = len(TNEF_PAYLOAD) + 1


def _plan(files: list[FileSpec], *, kept: bool = False) -> PartPlan:
    """The plan for the first winmail.dat part of an :func:`_outlook` message."""
    return PartPlan(0, TNEF_SIZE, files=files, kept=kept)


def _single(files: list[FileSpec], *, kept: bool = False) -> PartPlan:
    """The plan for a message that is one bare TNEF entity (payload exactly TNEF_PAYLOAD)."""
    return PartPlan(0, len(TNEF_PAYLOAD), files=files, kept=kept, top=True)


def _walk(raw: bytes) -> list[tuple[str, str | None, bytes]]:
    """``(content type, file name, decoded payload)`` of every leaf part."""
    message = message_from_bytes(raw, policy=default_policy)
    out = []
    for part in message.walk():
        if part.is_multipart():
            continue
        payload = part.get_payload(decode=True)
        assert isinstance(payload, bytes)
        out.append((part.get_content_type(), part.get_filename(), payload))
    return out


def _headers(raw: bytes) -> bytes:
    return raw.split(b"\r\n\r\n", 1)[0] if b"\r\n\r\n" in raw else raw.split(b"\n\n", 1)[0]


def test_the_tnef_part_becomes_the_files_and_the_rest_is_the_original() -> None:
    raw = _outlook(text=b"The sender's own words.")

    expanded = expand_mime(raw, [_plan(FILES)], None)

    # Everything before the winmail.dat part (headers included, DKIM-Signature too) is untouched.
    cut = raw.index(b"Content-Type: application/ms-tnef")
    assert expanded.startswith(raw[:cut])
    assert expanded.endswith(b"--outer-boundary--\r\n")
    leaves = _walk(expanded)
    assert [(kind, name, data) for kind, name, data in leaves[1:]] == [
        ("application/pdf", "Quarterly report.pdf", PDF),
        ("text/plain", "日本語.txt", TEXT),
    ]
    assert leaves[0][2].strip() == b"The sender's own words."
    assert b"winmail.dat" not in expanded and b"ms-tnef" not in expanded


def test_the_expansion_is_deterministic() -> None:
    raw = _outlook()
    plan = [_plan(FILES)]
    assert expand_mime(raw, plan, None) == expand_mime(raw, plan, None)


def test_an_empty_text_part_is_replaced_by_the_tnef_body() -> None:
    raw = _outlook(text=b"")

    expanded = expand_mime(raw, [_plan(FILES)], BodyPlan(html=False, text="Hello from RTF\n"))

    leaves = _walk(expanded)
    assert [(kind, name) for kind, name, _ in leaves] == [
        ("text/plain", None),
        ("application/pdf", "Quarterly report.pdf"),
        ("text/plain", "日本語.txt"),
    ]
    assert leaves[0][2].decode().strip() == "Hello from RTF"  # and no empty text part before it


def test_an_html_body_becomes_a_text_html_part() -> None:
    expanded = expand_mime(
        _outlook(), [_plan(FILES[:1])], BodyPlan(html=True, text="<p>Rich <b>text</b> é</p>")
    )

    kind, _, data = _walk(expanded)[0]
    assert kind == "text/html" and data.decode() == "<p>Rich <b>text</b> é</p>"


def test_a_body_with_no_text_part_leads_the_replacement() -> None:
    raw = _outlook()
    # No text part at all: cut it out so the TNEF is the only child.
    start = raw.index(b"--outer-boundary\r\nContent-Type: text/plain")
    end = raw.index(b"--outer-boundary\r\nContent-Type: application/ms-tnef")
    raw = raw[:start] + raw[end:]

    expanded = expand_mime(raw, [_plan(FILES[:1])], BodyPlan(html=False, text="Body"))

    assert [(k, n) for k, n, _ in _walk(expanded)] == [
        ("text/plain", None),
        ("application/pdf", "Quarterly report.pdf"),
    ]


def test_a_tnef_that_only_supplied_the_body_leaves_no_part_behind() -> None:
    raw = _outlook(text=b"")

    expanded = expand_mime(raw, [_plan([])], BodyPlan(html=False, text="Only the body\n"))

    assert [(k, n) for k, n, _ in _walk(expanded)] == [("text/plain", None)]
    assert b"winmail.dat" not in expanded and expanded.rstrip().endswith(b"--outer-boundary--")


def test_a_kept_original_stays_in_the_expansion_byte_for_byte() -> None:
    raw = _outlook(text=b"hi")
    start = raw.index(b"Content-Type: application/ms-tnef")
    original_part = raw[start : raw.index(b"--outer-boundary--")].rstrip(b"\r\n")

    expanded = expand_mime(raw, [_plan(FILES[:1], kept=True)], None)

    assert original_part in expanded
    assert [(k, n) for k, n, _ in _walk(expanded)] == [
        ("text/plain", None),
        ("application/ms-tnef", "winmail.dat"),
        ("application/pdf", "Quarterly report.pdf"),
    ]


def test_the_second_tnef_part_is_addressed_by_its_ordinal() -> None:
    raw = _outlook(text=b"hi", tnef_count=2)
    second = PartPlan(1, TNEF_SIZE, files=FILES[:1])

    expanded = expand_mime(raw, [second], None)

    kinds = [(k, n) for k, n, _ in _walk(expanded)]
    assert kinds == [
        ("text/plain", None),
        ("application/ms-tnef", "winmail.dat"),  # the first, untouched
        ("application/pdf", "Quarterly report.pdf"),
    ]


def test_bare_lf_messages_keep_bare_lf() -> None:
    raw = _outlook(newline=b"\n", text=b"hi")

    expanded = expand_mime(raw, [_plan(FILES)], None)

    assert b"\r" not in expanded
    assert [(k, n) for k, n, _ in _walk(expanded)][1:] == [
        ("application/pdf", "Quarterly report.pdf"),
        ("text/plain", "日本語.txt"),
    ]


def test_the_epilogue_survives() -> None:
    raw = _outlook(text=b"hi", epilogue=b"-- \r\nlist footer\r\n")

    assert expand_mime(raw, [_plan(FILES)], None).endswith(
        b"--outer-boundary--\r\n-- \r\nlist footer\r\n"
    )


def test_a_tnef_nested_in_an_inner_multipart_uses_the_inner_boundary() -> None:
    raw = (
        b"From: a@b.example\r\nSubject: nested\r\nMIME-Version: 1.0\r\n"
        b'Content-Type: multipart/mixed; boundary="outer"\r\n\r\n'
        b"--outer\r\nContent-Type: text/plain\r\n\r\nbody\r\n"
        b'--outer\r\nContent-Type: multipart/mixed; boundary="inner"\r\n\r\n'
        b"--inner\r\nContent-Type: application/ms-tnef; name=winmail.dat\r\n"
        b"Content-Transfer-Encoding: base64\r\n\r\n" + _wrap(TNEF_PAYLOAD) + b"--inner--\r\n"
        b"--outer--\r\n"
    )

    expanded = expand_mime(raw, [PartPlan(0, len(TNEF_PAYLOAD), files=FILES)], None)

    assert expanded.count(b"--inner\r\n") == 2 and expanded.endswith(b"--inner--\r\n--outer--\r\n")
    assert [n for _, n, _ in _walk(expanded)] == [None, "Quarterly report.pdf", "日本語.txt"]


def test_a_part_that_is_not_the_recorded_one_is_refused() -> None:
    raw = _outlook()
    with pytest.raises(ExpansionError, match="not the recorded"):
        expand_mime(raw, [PartPlan(0, 5, files=FILES)], None)
    with pytest.raises(ExpansionError, match="missing"):
        expand_mime(raw, [PartPlan(3, TNEF_SIZE, files=FILES)], None)
    with pytest.raises(ExpansionError):
        expand_mime(raw, [], None)


def test_a_new_part_holding_its_containers_boundary_is_refused() -> None:
    sneaky = BodyPlan(html=False, text="before\n--outer-boundary\nafter")
    with pytest.raises(ExpansionError, match="boundary"):
        expand_mime(_outlook(), [_plan(FILES)], sneaky)


def test_a_single_part_tnef_becomes_multipart_and_keeps_its_other_headers() -> None:
    raw = (
        b"Received: from relay.example by mx.example\r\n"
        b"X-Folded: one\r\n two\r\n\tthree\r\n"
        b"From: Olivia <olivia@remote.example>\r\n"
        b"To: user-a@example.org\r\n"
        b"Subject: just a winmail.dat\r\n"
        b"MIME-Version: 1.0\r\n"
        b'Content-Type: application/ms-tnef; name="winmail.dat"\r\n'
        b"Content-Transfer-Encoding: base64\r\n"
        b'Content-Disposition: attachment; filename="winmail.dat"\r\n\r\n' + _wrap(TNEF_PAYLOAD)
    )

    expanded = expand_mime(raw, [_single(FILES)], BodyPlan(html=False, text="From the TNEF\n"))

    head = _headers(expanded)
    for kept in (
        b"Received: from relay.example by mx.example\r\n",
        b"X-Folded: one\r\n two\r\n\tthree\r\n",
        b"From: Olivia <olivia@remote.example>\r\n",
        b"Subject: just a winmail.dat\r\n",
        b"MIME-Version: 1.0\r\n",
    ):
        assert kept in head + b"\r\n"
    assert b"Content-Transfer-Encoding: base64" not in head
    assert b"Content-Disposition" not in head and b"ms-tnef" not in head
    assert b"Content-Type: multipart/mixed; boundary=" in head
    assert [(k, n) for k, n, _ in _walk(expanded)] == [
        ("text/plain", None),
        ("application/pdf", "Quarterly report.pdf"),
        ("text/plain", "日本語.txt"),
    ]


def test_a_single_part_tnef_without_mime_version_gets_one() -> None:
    raw = (
        b"From: a@b.example\r\nSubject: s\r\n"
        b"Content-Type: application/ms-tnef\r\nContent-Transfer-Encoding: base64\r\n\r\n"
        + _wrap(TNEF_PAYLOAD)
    )

    expanded = expand_mime(raw, [_single(FILES[:1])], None)

    assert b"MIME-Version: 1.0\r\n" in _headers(expanded) + b"\r\n"
    assert [n for _, n, _ in _walk(expanded)] == ["Quarterly report.pdf"]


def test_a_kept_single_part_tnef_becomes_a_part_with_its_own_headers() -> None:
    raw = (
        b"From: a@b.example\r\nMIME-Version: 1.0\r\n"
        b'Content-Type: application/ms-tnef; name="winmail.dat"\r\n'
        b"Content-Transfer-Encoding: base64\r\n\r\n" + _wrap(TNEF_PAYLOAD)
    )

    expanded = expand_mime(raw, [_single(FILES[:1], kept=True)], None)

    leaves = _walk(expanded)
    assert [(k, n) for k, n, _ in leaves] == [
        ("application/ms-tnef", "winmail.dat"),
        ("application/pdf", "Quarterly report.pdf"),
    ]
    assert leaves[0][2] == TNEF_PAYLOAD  # the kept part still decodes to the same bytes


def test_a_single_part_plan_refuses_a_multipart() -> None:
    with pytest.raises(ExpansionError):
        expand_mime(_outlook(), [_single(FILES)], None)


def test_the_expansion_parses_with_the_email_package_as_valid_mime() -> None:
    expanded = expand_mime(_outlook(), [_plan(FILES)], BodyPlan(False, "body"))
    message = message_from_bytes(expanded, policy=default_policy)
    assert isinstance(message, EmailMessage)
    assert message.defects == [] and all(p.defects == [] for p in message.walk())


def test_an_alternative_body_is_left_alone_and_a_forwarded_message_is_not_entered() -> None:
    nested = (
        b"From: x@y.example\r\nSubject: inner\r\nMIME-Version: 1.0\r\n"
        b'Content-Type: multipart/mixed; boundary="in"\r\n\r\n'
        b"--in\r\nContent-Type: application/ms-tnef; name=winmail.dat\r\n"
        b"Content-Transfer-Encoding: base64\r\n\r\nAAAA\r\n--in--\r\n"
    )
    raw = (
        b"From: a@b.example\r\nSubject: outer\r\nMIME-Version: 1.0\r\n"
        b'Content-Type: multipart/mixed; boundary="outer"\r\n\r\n'
        b'--outer\r\nContent-Type: multipart/alternative; boundary="alt"\r\n\r\n'
        b"--alt\r\nContent-Type: text/plain\r\n\r\nplain words\r\n"
        b"--alt\r\nContent-Type: text/html\r\n\r\n<p>html words</p>\r\n--alt--\r\n"
        b"--outer\r\nContent-Type: message/rfc822\r\n\r\n" + nested + b"\r\n"
        b"--outer\r\nContent-Type: application/ms-tnef; name=winmail.dat\r\n"
        b"Content-Transfer-Encoding: base64\r\n\r\n" + _wrap(TNEF_PAYLOAD) + b"--outer--\r\n"
    )

    expanded = expand_mime(raw, [PartPlan(0, len(TNEF_PAYLOAD), files=FILES[:1])], None)

    assert nested in expanded  # the forwarded message, with its own winmail.dat, is untouched
    assert b"plain words" in expanded and b"<p>html words</p>" in expanded
    assert expanded.count(b"application/ms-tnef") == 1  # only the forwarded one's remains
    assert expanded.endswith(b"--outer--\r\n")
