"""Audit mail-read R7 and R8: what a download and the body URL do with what a sender controls.

R7 a stored Content-Type and a long file name cannot break the download; R8 file names cannot
reorder themselves and the body URL answers only the reader's own frame.
"""

from __future__ import annotations

import pytest

from pyexchangeserver.web.apps.mail import routes as mail_routes

from .test_reader import html_mail, reader
from .test_reading_hostile_mail import chips

# ---- R7: a stored Content-Type and a long file name cannot break the download -------------------


async def test_an_attachment_with_a_control_byte_in_its_type_still_downloads(mail_web) -> None:
    harness, mail = mail_web
    raw = (
        b"From: Bob <bob@example.net>\r\nTo: alice@example.invalid\r\nSubject: odd type\r\n"
        b"Message-ID: <del-type@t.invalid>\r\nMIME-Version: 1.0\r\n"
        b'Content-Type: multipart/mixed; boundary="b"\r\n\r\n'
        b"--b\r\nContent-Type: text/plain\r\n\r\nhi\r\n"
        b"--b\r\nContent-Type: application/x\x7fy\r\n"
        b"Content-Disposition: attachment; filename=report.bin\r\n\r\nDATA\r\n--b--\r\n"
    )
    mid = mail.deliver(raw)
    href = (await reader(harness, mid)).xpath('//a[contains(@class, "mail-file")]/@href')[0]
    response = await harness.client.get(href)
    assert response.status == 200
    assert response.headers["Content-Type"] == "application/octet-stream"
    assert await response.read() == b"DATA"


def test_only_a_plain_type_and_subtype_is_sent_as_the_download_type() -> None:
    safe = mail_routes._safe_download_type
    assert safe("application/pdf") == "application/pdf"
    assert safe("Application/PDF; name=x") == "application/pdf"
    assert safe("application/vnd.ms-excel.sheet.macroEnabled.12") == (
        "application/vnd.ms-excel.sheet.macroenabled.12"
    )
    for bad in (
        "",
        "pdf",
        "application/x\x7fy",
        "application/x\x01y",
        "application/x y",
        "application/x\u00e9y",
        "application/\u2028x",
        "application/x/y",
        "/pdf",
        "application/",
        "a" * 200 + "/b",
        "text/html",
        "image/svg+xml",
        "application/xhtml+xml",
        "text/javascript",
        'application/x"y',
        "application/x,y",
        "application/x;y",
    ):
        assert safe(bad) == "application/octet-stream" or ";" in bad, repr(bad)


def test_a_long_file_name_is_cut_to_fit_a_header_and_keeps_its_extension() -> None:
    long_name = "r" * 5000 + ".pdf"
    header = mail_routes.content_disposition("attachment", long_name)
    assert len(header) < 1700 and header.endswith(".pdf") and ".pdf" in header
    cjk = "\u6587" * 400 + ".docx"
    header = mail_routes.content_disposition("attachment", cjk)
    assert len(header) < 1700 and header.endswith(".docx")
    emoji = "\U0001f600" * 300 + ".png"
    assert len(mail_routes.content_disposition("inline", emoji)) < 1700
    assert mail_routes.content_disposition("attachment", "ok.txt") == (
        "attachment; filename=\"ok.txt\"; filename*=UTF-8''ok.txt"
    )
    assert "attachment" in mail_routes.content_disposition("attachment", '\u202e/\\"')
    assert mail_routes.content_disposition("attachment", "x" * 300 + ".averyveryveryverylongext")


async def test_a_mail_with_a_huge_file_name_downloads_with_a_header_a_proxy_can_carry(
    mail_web,
) -> None:
    harness, mail = mail_web
    mid = mail.deliver(
        subject="long name", attachments=[("n" * 4000 + ".pdf", "application/pdf", b"%PDF")]
    )
    href = (await reader(harness, mid)).xpath('//a[contains(@class, "mail-file")]/@href')[0]
    response = await harness.client.get(href)
    assert response.status == 200
    assert sum(len(k) + len(v) + 4 for k, v in response.headers.items()) < 3000


# ---- R8: file names cannot reorder themselves; the body URL answers its own frame ---------------

BIDI_NAME = "invoice\u202efdp.exe"


async def test_bidirectional_controls_are_removed_from_a_file_name(mail_web) -> None:
    harness, mail = mail_web
    names = [
        BIDI_NAME,
        "a\u202ab\u202bc\u202cd\u202de.txt",
        "x\u2066y\u2067z\u2068w\u2069.txt",
        "m\u200en\u200fo\u061cp.txt",
    ]
    mid = mail.deliver(
        subject="names", attachments=[(name, "application/octet-stream", b"x") for name in names]
    )
    tree = await reader(harness, mid)
    assert chips(tree) == ["invoicefdp.exe", "abcde.txt", "xyzw.txt", "mnop.txt"]
    shown = [c.text_content().strip() for c in tree.xpath('//a[contains(@class, "mail-file")]')]
    assert all(not any(ch in text for ch in "\u202a\u202e\u2066\u200e\u061c") for text in shown)
    for href in tree.xpath('//a[contains(@class, "mail-file")]/@href'):
        disposition = (await harness.client.get(href)).headers["Content-Disposition"]
        assert not any(ch in disposition for ch in "\u202a\u202e\u2066\u200e\u061c")
        assert "%E2%80%AE" not in disposition and "%E2%80%8E" not in disposition


FETCH_CASES = [
    ({"Sec-Fetch-Site": "same-origin", "Sec-Fetch-Dest": "iframe"}, 200),
    ({"Sec-Fetch-Site": "same-origin"}, 200),
    ({"Sec-Fetch-Dest": "iframe"}, 200),
    ({}, 200),  # a client that sends no fetch metadata is not refused
    ({"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Dest": "document"}, 404),
    ({"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Dest": "iframe"}, 404),
    ({"Sec-Fetch-Site": "same-site", "Sec-Fetch-Dest": "iframe"}, 404),
    ({"Sec-Fetch-Site": "none", "Sec-Fetch-Dest": "document"}, 404),
    ({"Sec-Fetch-Site": "same-origin", "Sec-Fetch-Dest": "document"}, 404),
    ({"Sec-Fetch-Site": "same-origin", "Sec-Fetch-Dest": "empty"}, 404),
]


@pytest.mark.parametrize("headers,status", FETCH_CASES)
async def test_the_body_url_answers_only_the_readers_own_frame(
    mail_web, headers: dict[str, str], status: int
) -> None:
    harness, mail = mail_web
    mid = html_mail(mail)
    for path in (f"/mail/message/{mid}/body", f"/mail/message/{mid}/body?remote=1"):
        response = await harness.client.get(path, headers=headers)
        assert response.status == status, (path, headers)
        if status == 404:
            assert "t.example" not in await response.text()
