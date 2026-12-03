"""The MIME tree walk: every body and attachment of the real-world shapes.

Fixtures are synthesized in the shape of what Apple Mail, Gmail and Outlook actually send (no real
mail is copied here). ``parse_message`` must find every leaf at any depth: each non-body leaf is an
attachment row, the text of a body split around an inline picture is not cut short, and nothing
that is only a container (or another rendering of the text) becomes a phantom row.
"""

from __future__ import annotations

import pytest

from mime_fixtures import (
    _JPEG,
    _PDF,
    _PNG,
    CALENDAR_ALTERNATIVE,
    binary,
    message,
    multipart,
    rows,
    text,
)
from pyexchangeserver.content.mime import parse_message

# --- Apple Mail --------------------------------------------------------------------------------


def test_apple_mail_rich_text_with_an_inline_photo() -> None:
    """alternative(plain, related(html, jpeg)): the picture is an inline attachment of the HTML."""
    raw = message(
        multipart(
            "alternative",
            text("plain", "Look at this\n"),
            multipart(
                "related",
                text(
                    "html",
                    '<html><body><p>Look at this</p><img src="cid:photo1@apple"></body></html>',
                ),
                binary(
                    "image/jpeg",
                    _JPEG,
                    name="IMG_0001.jpeg",
                    disposition="inline",
                    cid="photo1@apple",
                ),
            ),
        )
    )
    parsed = parse_message(raw)
    assert rows(parsed) == [("IMG_0001.jpeg", "image/jpeg", "photo1@apple", True)]
    assert parsed.attachments[0].content == _JPEG
    assert parsed.body_text is not None and parsed.body_text.startswith("Look at this")
    assert parsed.body_html is not None and "cid:photo1@apple" in parsed.body_html
    assert parsed.native_body_type == 2


def test_apple_mail_html_split_around_a_pdf_keeps_the_text_after_it() -> None:
    """alternative(plain, mixed(html, pdf, html)): the pdf is found and the text after it kept."""
    raw = message(
        multipart(
            "alternative",
            text("plain", "hello\n\nbye\n"),
            multipart(
                "mixed",
                text(
                    "html",
                    "<html><head><meta charset=utf-8></head><body><p>hello</p></body></html>",
                ),
                binary("application/pdf", _PDF, name="report.pdf", disposition="inline"),
                text(
                    "html", "<html><head><meta charset=utf-8></head><body><p>bye</p></body></html>"
                ),
            ),
        )
    )
    parsed = parse_message(raw)
    # An "inline" PDF with no Content-ID cannot be shown in the body: an ordinary attachment.
    assert rows(parsed) == [("report.pdf", "application/pdf", None, False)]
    assert parsed.body_html is not None
    assert "hello" in parsed.body_html and "bye" in parsed.body_html
    assert parsed.body_html.index("hello") < parsed.body_html.index("bye")
    assert parsed.body_html.count("<body") == 1 and parsed.body_html.count("</body>") == 1


def test_apple_mail_plain_text_with_an_attachment_in_the_middle() -> None:
    raw = message(
        multipart(
            "mixed",
            text("plain", "before the file\n"),
            binary("application/pdf", _PDF, name="a.pdf", disposition="inline"),
            text("plain", "after the file\n"),
        )
    )
    parsed = parse_message(raw)
    assert rows(parsed) == [("a.pdf", "application/pdf", None, False)]
    assert parsed.body_text == "before the file\nafter the file\n"
    assert parsed.native_body_type == 1


# --- Gmail -------------------------------------------------------------------------------------


def test_gmail_related_alternative_with_inline_image() -> None:
    """related(alternative(plain, html), png): the inline logo, not a phantom container row."""
    raw = message(
        multipart(
            "related",
            multipart(
                "alternative",
                text("plain", "Hi\n"),
                text("html", '<div dir="ltr">Hi <img src="cid:ii_logo"></div>'),
            ),
            binary("image/png", _PNG, name="logo.png", disposition="inline", cid="ii_logo"),
        )
    )
    parsed = parse_message(raw)
    assert rows(parsed) == [("logo.png", "image/png", "ii_logo", True)]
    assert parsed.body_text == "Hi\n"
    assert parsed.body_html is not None and "ii_logo" in parsed.body_html


def test_gmail_mixed_alternative_and_pdf() -> None:
    raw = message(
        multipart(
            "mixed",
            multipart(
                "alternative",
                text("plain", "see attached\n"),
                text("html", "<div>see attached</div>"),
            ),
            binary("application/pdf", _PDF, name="Invoice 7.pdf", disposition="attachment"),
        )
    )
    parsed = parse_message(raw)
    assert rows(parsed) == [("Invoice 7.pdf", "application/pdf", None, False)]
    assert parsed.body_text == "see attached\n"


def test_gmail_inline_image_and_file_in_mixed_related() -> None:
    raw = message(
        multipart(
            "mixed",
            multipart(
                "related",
                multipart(
                    "alternative",
                    text("plain", "pic below\n"),
                    text("html", '<p>pic below</p><img src="cid:img1">'),
                ),
                binary("image/png", _PNG, name="pic.png", disposition="inline", cid="img1"),
            ),
            binary("application/pdf", _PDF, name="doc.pdf", disposition="attachment"),
        )
    )
    parsed = parse_message(raw)
    assert rows(parsed) == [
        ("pic.png", "image/png", "img1", True),
        ("doc.pdf", "application/pdf", None, False),
    ]


def test_gmail_amp_and_calendar_renderings_are_not_attachments() -> None:
    raw = message(
        multipart(
            "alternative",
            text("plain", "invite\n"),
            text("x-amp-html", "<html amp4email></html>"),
            text("html", "<p>invite</p>"),
            CALENDAR_ALTERNATIVE,
        )
    )
    parsed = parse_message(raw)
    assert parsed.attachments == []
    assert parsed.body_text == "invite\n" and parsed.body_html == "<p>invite</p>"


# --- Outlook -----------------------------------------------------------------------------------


def test_outlook_mixed_alternative_with_a_named_attachment() -> None:
    raw = message(
        multipart(
            "mixed",
            multipart(
                "alternative", text("plain", "Quarterly\n"), text("html", "<p>Quarterly</p>")
            ),
            binary(
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                b"PK\x03\x04docx",
                name="Q3.docx",
                disposition="attachment",
            ),
        )
    )
    parsed = parse_message(raw)
    assert [r[0] for r in rows(parsed)] == ["Q3.docx"]
    assert parsed.native_body_type == 2 and parsed.body_text == "Quarterly\n"


def test_outlook_ics_attachment_beside_a_calendar_alternative() -> None:
    raw = message(
        multipart(
            "mixed",
            multipart(
                "alternative",
                text("plain", "meeting\n"),
                text("html", "<p>meeting</p>"),
                CALENDAR_ALTERNATIVE,
            ),
            binary(
                "application/ics",
                b"BEGIN:VCALENDAR\r\nEND:VCALENDAR\r\n",
                name="invite.ics",
                disposition="attachment",
            ),
        )
    )
    assert [r[0] for r in rows(parse_message(raw))] == ["invite.ics"]


# --- structure edge cases ----------------------------------------------------------------------


def test_nested_mixed_in_mixed_yields_no_phantom_container_row() -> None:
    raw = message(
        multipart(
            "mixed",
            text("plain", "body\n"),
            multipart(
                "mixed", binary("image/png", _PNG, name="inner.png", disposition="attachment")
            ),
        )
    )
    assert rows(parse_message(raw)) == [("inner.png", "image/png", None, False)]


def test_related_resources_are_attachments_and_start_names_the_root() -> None:
    raw = message(
        multipart(
            "related",
            binary("image/png", _PNG, name="res.png", disposition="inline", cid="res"),
            text("html", '<img src="cid:res"> root', extra="Content-ID: <root>\r\n"),
            params='; start="<root>"',
        )
    )
    parsed = parse_message(raw)
    assert parsed.body_html == '<img src="cid:res"> root'
    assert rows(parsed) == [("res.png", "image/png", "res", True)]


def test_attachments_repeated_across_alternatives_count_once() -> None:
    same = binary("application/pdf", _PDF, name="x.pdf", disposition="attachment")
    raw = message(
        multipart(
            "alternative",
            multipart("mixed", text("plain", "a\n"), same),
            multipart("mixed", text("html", "<p>a</p>"), same),
        )
    )
    assert [r[0] for r in rows(parse_message(raw))] == ["x.pdf"]


def test_signed_message_lists_the_signature_as_an_attachment() -> None:
    raw = message(
        multipart(
            "signed",
            multipart("mixed", text("plain", "signed text\n")),
            binary(
                "application/pkcs7-signature", b"sig", name="smime.p7s", disposition="attachment"
            ),
            params='; protocol="application/pkcs7-signature"',
        )
    )
    parsed = parse_message(raw)
    assert [r[0] for r in rows(parsed)] == ["smime.p7s"]
    assert parsed.body_text == "signed text\n"


def test_document_order_of_attachments_is_kept() -> None:
    raw = message(
        multipart(
            "mixed",
            text("plain", "x\n"),
            binary("image/png", _PNG, name="1.png", disposition="attachment"),
            multipart("mixed", binary("image/png", _PNG, name="2.png", disposition="attachment")),
            binary("image/png", _PNG, name="3.png", disposition="attachment"),
        )
    )
    assert [r[0] for r in rows(parse_message(raw))] == ["1.png", "2.png", "3.png"]


def test_inline_means_content_id_plus_inline_or_referenced() -> None:
    raw = message(
        multipart(
            "related",
            text("html", '<img src="cid:shown"> <img src="cid:cidonly">'),
            binary("image/png", _PNG, name="a.png", disposition="inline", cid="shown"),
            binary("image/png", _PNG, name="b.png", disposition="attachment", cid="cidonly"),
            binary("image/png", _PNG, name="c.png", disposition="inline"),
        )
    )
    flags = {r[0]: r[3] for r in rows(parse_message(raw))}
    assert flags == {"a.png": True, "b.png": True, "c.png": False}


def test_a_percent_encoded_cid_reference_still_counts() -> None:
    raw = message(
        multipart(
            "related",
            text("html", '<img src="cid:logo.png%4001D8A4D0">'),
            binary(
                "image/png",
                _PNG,
                name="logo.png",
                disposition="attachment",
                cid="logo.png@01D8A4D0",
            ),
        )
    )
    assert [r[3] for r in rows(parse_message(raw))] == [True]


# --- single-part and forwarded messages --------------------------------------------------------


def test_single_part_text_attachment_is_an_attachment() -> None:
    raw = message(
        'Content-Type: text/plain; charset="utf-8"\r\n'
        'Content-Disposition: attachment; filename="notes.txt"\r\n\r\nthe file\r\n'
    )
    parsed = parse_message(raw)
    assert rows(parsed) == [("notes.txt", "text/plain", None, False)]
    assert parsed.attachments[0].content.startswith(b"the file")
    assert parsed.body_text is None


def test_single_part_binary_message_is_an_attachment() -> None:
    raw = message(binary("application/pdf", _PDF, name="only.pdf", disposition="attachment"))
    parsed = parse_message(raw)
    assert rows(parsed) == [("only.pdf", "application/pdf", None, False)]
    assert parsed.attachments[0].content == _PDF


def test_a_single_text_part_is_still_just_the_body() -> None:
    parsed = parse_message(message(text("plain", "just text")))
    assert parsed.attachments == [] and parsed.body_text == "just text\r\n"


def test_forwarded_message_attachment_is_named_after_its_subject() -> None:
    inner = "From: carol@example.org\r\nSubject: Budget: Q3 / Q4?\r\n\r\nthe original\r\n"
    raw = message(
        multipart(
            "mixed",
            text("plain", "fyi\n"),
            f"Content-Type: message/rfc822\r\nContent-Disposition: attachment\r\n\r\n{inner}",
        )
    )
    parsed = parse_message(raw)
    ((name, ctype, _cid, _inline),) = rows(parsed)
    assert ctype == "message/rfc822" and name == "Budget Q3 Q4.eml"
    assert b"the original" in parsed.attachments[0].content


def test_a_multipart_without_a_boundary_is_read_as_text() -> None:
    raw = message("Content-Type: multipart/mixed\r\n\r\nplain words, no parts\r\n")
    parsed = parse_message(raw)
    assert parsed.body_text is not None and "plain words" in parsed.body_text
    assert parsed.attachments == []


# --- 8-bit headers and the code page -----------------------------------------------------------


def _eight_bit(subject: bytes, charset: str) -> bytes:
    return (
        b"From: =?utf-8?q?Alice?= <alice@example.net>\r\nTo: bob@example.com\r\nSubject: "
        + subject
        + f'\r\nContent-Type: text/plain; charset="{charset}"\r\n'.encode()
        + b"Content-Transfer-Encoding: 8bit\r\n\r\nbody\r\n"
    )


@pytest.mark.parametrize(
    ("subject", "charset", "expected"),
    [
        ("会议通知".encode("gb2312"), "gb2312", "会议通知"),
        ("café résumé".encode(), "utf-8", "café résumé"),
        ("café".encode("cp1252"), "windows-1252", "café"),
        ("会议".encode("gb18030"), "us-ascii", "会议"),
        # raw UTF-8 in a message that declares Latin-1: valid UTF-8 wins over the label
        ("café".encode(), "iso-8859-1", "café"),
    ],
)
def test_raw_eight_bit_header_bytes_are_decoded(
    subject: bytes, charset: str, expected: str
) -> None:
    assert parse_message(_eight_bit(subject, charset)).subject == expected


def test_eight_bit_display_names_are_decoded_too() -> None:
    raw = (
        b'From: "' + "李明".encode("gb2312") + b'" <li@example.cn>\r\n'
        b"To: bob@example.com\r\nSubject: hi\r\n"
        b'Content-Type: text/plain; charset="gb2312"\r\n\r\nbody\r\n'
    )
    sender = parse_message(raw).sender
    assert sender is not None and sender.name == "李明" and sender.address == "li@example.cn"


def test_a_bare_calendar_part_is_the_message_not_an_attachment() -> None:
    raw = message(
        "Content-Type: text/calendar; method=REQUEST; charset=utf-8\r\n\r\n"
        "BEGIN:VCALENDAR\r\nEND:VCALENDAR\r\n"
    )
    parsed = parse_message(raw)
    assert parsed.attachments == [] and parsed.body_text is None
