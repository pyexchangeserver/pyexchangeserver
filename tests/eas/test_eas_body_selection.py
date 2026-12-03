"""Body selection and serialization for EAS (MIME support, the 8-bit MIME body,
notes and the Preview).

Unit level, no server: a transient ``Item`` through the serializers the Sync, ItemOperations and
Search handlers share. The end-to-end wire behaviour (sticky Options, nested MIME across the
protocols) is in ``test_eas_body_options.py``.
"""

from __future__ import annotations

import base64
from typing import cast

import pytest
from sqlalchemy.orm import Session

from pyexchangeserver.eas.dataclasses.base import for_folder
from pyexchangeserver.eas.dataclasses.email import (
    BodyPreference,
    UnsupportedChangeError,
    _serialize_body,
    parse_body_preferences,
)
from pyexchangeserver.eas.dataclasses.notes import NOTES, _rtf_escape, _to_rtf
from pyexchangeserver.eas.wbxml import Element, decode, encode
from pyexchangeserver.store import Item


def _body(item: Item, *prefs: BodyPreference, mail: bool = True) -> Element:
    return _serialize_body(item, list(prefs), mail=mail)


def _tag(body: Element, tag: str) -> str | None:
    node = body.find(tag)
    return node.text if node is not None else None


def _mail(
    *, native: int = 1, body: str = "hello", mime: bytes | None = None, cls: str = "IPM.Note"
) -> Item:
    return Item(
        native_body_type=native,
        body=body,
        mime_blob=mime,
        message_class=cls,
        subject="Subject",
    )


MIME = b"From: a@b.example\r\nTo: c@d.example\r\nContent-Type: text/plain\r\n\r\nhello\r\n"


# --- MIME only per MIMESupport, only for mail -------------------------------------------


def test_type4_is_not_answered_without_mimesupport() -> None:
    """MIMESupport defaults to 0 ([MS-ASCMD] 2.2.3.110): 'Never send MIME data'. A client that
    lists Type 2 and Type 4 gets the HTML; one that lists only Type 4 gets a Body that names the
    native type and size and carries no Data (what Exchange answers, MSASCMD_S08_TC08)."""
    item = _mail(native=2, body="<p>Hi</p>", mime=MIME)
    both = _body(item, BodyPreference(type=4), BodyPreference(type=2))
    assert _tag(both, "Type") == "2" and _tag(both, "Data") == "<p>Hi</p>"

    only_mime = _body(item, BodyPreference(type=4))
    assert _tag(only_mime, "Type") == "2"
    assert _tag(only_mime, "EstimatedDataSize") == str(len(b"<p>Hi</p>"))
    assert _tag(only_mime, "Truncated") == "1"
    assert only_mime.find("Data") is None


def test_type4_with_mimesupport_2_sends_the_mime() -> None:
    item = _mail(native=2, body="<p>Hi</p>", mime=MIME)
    body = _body(item, BodyPreference(type=2), BodyPreference(type=4, mime_support=2))
    assert _tag(body, "Type") == "4"
    assert _tag(body, "Data") == MIME.decode("latin-1")
    assert _tag(body, "EstimatedDataSize") == str(len(MIME))


def test_mimesupport_1_sends_mime_for_smime_only() -> None:
    plain = _mail(native=1, body="hello", mime=MIME)
    asked = (BodyPreference(type=1), BodyPreference(type=4, mime_support=1))
    assert _tag(_body(plain, *asked), "Type") == "1"

    signed_mime = (
        b"From: a@b.example\r\nContent-Type: multipart/signed; protocol="
        b'"application/pkcs7-signature"; boundary=x\r\n\r\n--x\r\n\r\nbody\r\n--x--\r\n'
    )
    signed = _mail(native=1, body="body", mime=signed_mime)
    assert _tag(_body(signed, *asked), "Type") == "4"
    classed = _mail(native=1, body="body", mime=MIME, cls="IPM.Note.SMIME.MultipartSigned")
    assert _tag(_body(classed, *asked), "Type") == "4"


def test_mime_truncation_caps_the_mime_bytes() -> None:
    """MIMETruncation 1 = 4096 bytes, 0 = all of it ([MS-ASCMD] 2.2.3.111; S19_TC43)."""
    mime = b"Subject: x\r\n\r\n" + b"X" * 10000
    item = _mail(mime=mime)

    def served(truncation: int | None, size: int | None = None) -> Element:
        pref = BodyPreference(
            type=4, mime_support=2, mime_truncation=truncation, truncation_size=size
        )
        return _body(item, pref)

    assert len(_tag(served(1), "Data") or "") == 4096 and _tag(served(1), "Truncated") == "1"
    assert len(_tag(served(7), "Data") or "") == len(mime) and _tag(served(7), "Truncated") == "0"
    assert len(_tag(served(8), "Data") or "") == len(mime)
    assert served(0).find("Data") is None and _tag(served(0), "Truncated") == "1"
    # the smaller of MIMETruncation and the preference's own TruncationSize wins
    assert len(_tag(served(1, 100), "Data") or "") == 100
    assert _tag(served(1), "EstimatedDataSize") == str(len(mime))


def test_a_pim_body_is_never_emptied_because_type4_was_offered() -> None:
    note = _mail(native=1, body="Bring the form\nand the key", mime=None, cls="IPM.Appointment")
    only_mime = _body(note, BodyPreference(type=4, mime_support=2), mail=False)
    assert (
        _tag(only_mime, "Type") == "1" and _tag(only_mime, "Data") == "Bring the form\nand the key"
    )
    mime_first = _body(
        note,
        BodyPreference(type=4, mime_support=2),
        BodyPreference(type=2),
        mail=False,
    )
    assert _tag(mime_first, "Type") == "2"
    assert "Bring the form" in (_tag(mime_first, "Data") or "")


def test_an_item_without_stored_mime_falls_through_to_text() -> None:
    item = _mail(native=1, body="draft text", mime=None)
    body = _body(item, BodyPreference(type=4, mime_support=2), BodyPreference(type=1))
    assert _tag(body, "Type") == "1" and _tag(body, "Data") == "draft text"


def test_rtf_is_not_labelled_when_not_produced() -> None:
    """A Type 3 only request is answered in a real type, never plain text labelled RTF."""
    body = _body(_mail(native=2, body="<b>x</b>"), BodyPreference(type=3), mail=False)
    assert _tag(body, "Type") == "2" and _tag(body, "Data") == "<b>x</b>"


def test_the_native_type_wins_when_listed_else_the_first_listed() -> None:
    html = _mail(native=2, body="<p>a</p>")
    assert _tag(_body(html, BodyPreference(type=1), BodyPreference(type=2)), "Type") == "2"
    plain = _mail(native=1, body="a")
    assert _tag(_body(plain, BodyPreference(type=2), BodyPreference(type=1)), "Type") == "1"
    assert _tag(_body(plain, BodyPreference(type=2)), "Type") == "2"


def test_no_preference_serves_plain_text_untruncated() -> None:
    body = _body(_mail(native=2, body="<p>a</p><p>b</p>"))
    assert _tag(body, "Type") == "1" and _tag(body, "Data") == "a\n\nb"
    assert _tag(body, "Truncated") == "0"


def test_the_options_parser_reads_mimesupport_truncation_and_preview() -> None:
    options = Element("AirSync", "Options")
    options.add(Element("AirSync", "MIMESupport", text="2"))
    options.add(Element("AirSync", "MIMETruncation", text="3"))
    options.add(Element("AirSync", "MIMESupport", text="0"))  # a repeat: undefined, the first wins
    first = options.add(Element("AirSyncBase", "BodyPreference"))
    first.add(Element("AirSyncBase", "Type", text="2"))
    first.add(Element("AirSyncBase", "TruncationSize", text="1000"))
    first.add(Element("AirSyncBase", "Preview", text="300"))
    options.add(Element("AirSyncBase", "BodyPreference")).add(
        Element("AirSyncBase", "Type", text="x")  # not a number: skipped
    )
    ((pref,)) = parse_body_preferences(options)
    assert (pref.type, pref.truncation_size, pref.preview) == (2, 1000, 255)
    assert (pref.mime_support, pref.mime_truncation) == (2, 3)
    assert parse_body_preferences(None) == []
    negative = Element("AirSync", "Options")
    pref = negative.add(Element("AirSyncBase", "BodyPreference"))
    pref.add(Element("AirSyncBase", "Type", text="1"))
    pref.add(Element("AirSyncBase", "TruncationSize", text="-5"))
    assert parse_body_preferences(negative)[0].truncation_size == 0
    bare = Element("AirSync", "Options")
    bare.add(Element("AirSyncBase", "BodyPreference")).add(Element("AirSyncBase", "Type", text="1"))
    assert parse_body_preferences(bare)[0].mime_support == 0


# --- Type 4 MIME of an 8-bit message is not double-encoded ------------------------------


def _wire(body: Element) -> Element:
    """The Body after a WBXML round trip, as a client sees it."""
    root = Element("AirSync", "ApplicationData")
    root.add(body)
    decoded = decode(encode(root))
    found = decoded.find("Body")
    assert found is not None
    return found


def test_utf8_eight_bit_mime_arrives_as_the_same_bytes() -> None:
    mime = "Subject: café\r\nContent-Transfer-Encoding: 8bit\r\n\r\ncafé 中文\r\n".encode()
    body = _wire(_body(_mail(mime=mime), BodyPreference(type=4, mime_support=2)))
    data = body.find("Data")
    assert data is not None and data.text is not None
    assert data.text.encode("utf-8") == mime  # not 'cafÃ©'
    assert _tag(body, "EstimatedDataSize") == str(len(mime))


def test_utf8_eight_bit_mime_truncates_on_a_character_boundary() -> None:
    mime = ("Subject: x\r\n\r\n" + "中" * 20).encode()
    pref = BodyPreference(type=4, mime_support=2, truncation_size=len(b"Subject: x\r\n\r\n") + 4)
    body = _wire(_body(_mail(mime=mime), pref))
    data = body.find("Data")
    assert data is not None and data.text is not None
    assert data.text.endswith("中") and data.text.count("中") == 1  # 4 bytes: one whole char
    assert _tag(body, "Truncated") == "1"


def test_non_utf8_eight_bit_mime_rides_as_opaque_bytes() -> None:
    mime = b"Subject: x\r\nContent-Type: text/plain; charset=iso-8859-1\r\n\r\ncaf\xe9\r\n"
    body = _wire(_body(_mail(mime=mime), BodyPreference(type=4, mime_support=2)))
    data = body.find("Data")
    assert data is not None and data.text is None and data.data == mime


def test_iso_2022_jp_keeps_its_escape_bytes() -> None:
    """ESC is a control character a WBXML string cannot carry: 7-bit ISO-2022-JP rides OPAQUE."""
    mime = b"Subject: x\r\n\r\n\x1b$B$3$s$K$A$O\x1b(B\r\n"
    body = _wire(_body(_mail(mime=mime), BodyPreference(type=4, mime_support=2)))
    data = body.find("Data")
    assert data is not None and data.data == mime


def test_seven_bit_mime_with_angle_brackets_stays_an_inline_string() -> None:
    """The Interop client's decoder breaks on OPAQUE carrying '<' (S19_TC18/TC44)."""
    mime = b"Message-ID: <17999.42@y.net>\r\nFrom: <a@b.example>\r\n\r\nhi\r\n"
    body = _wire(_body(_mail(mime=mime), BodyPreference(type=4, mime_support=2)))
    data = body.find("Data")
    assert data is not None and data.data is None and data.text == mime.decode("ascii")


# --- Preview, when the client asks for one ------------------------------------------------


def test_preview_follows_the_preference_and_is_never_beside_plain_data() -> None:
    item = _mail(native=2, body="<p>The quick brown fox jumps</p>")
    item.body_preview = "The quick brown fox jumps"
    html = _body(item, BodyPreference(type=2, preview=9))
    assert _tag(html, "Preview") == "The quick"
    assert [c.tag for c in html.children] == [
        "Type",
        "EstimatedDataSize",
        "Truncated",
        "Data",
        "Preview",
    ]
    # Type 1 with its Data: the preview is redundant and not sent ([MS-ASAIRS] 2.2.2.35.1)
    assert _body(item, BodyPreference(type=1, preview=9)).find("Preview") is None
    # not asked for / asked for none
    assert _body(item, BodyPreference(type=2)).find("Preview") is None
    assert _body(item, BodyPreference(type=2, preview=0)).find("Preview") is None
    # only mail carries one
    assert _body(item, BodyPreference(type=2, preview=9), mail=False).find("Preview") is None


# --- notes ---------------------------------------------------------------------------------


def _note(body: str, native: int = 1) -> Item:
    return Item(message_class="IPM.StickyNote", subject="n", body=body, native_body_type=native)


def test_note_rtf_keeps_line_breaks_and_non_ascii_text() -> None:
    assert _rtf_escape("a\nb") == "a\\par\nb"
    assert _rtf_escape("{x}\\") == "\\{x\\}\\\\"
    assert _rtf_escape("a\x0bb") == "a\\'0bb"
    assert _rtf_escape("café 中 \U0001f600") == "caf\\u233? \\u20013? \\u-10179?\\u-8704?"
    rtf = base64.b64decode(_to_rtf("one\ntwo")).decode("ascii")
    assert rtf.startswith("{\\rtf1") and "one\\par\ntwo}" in rtf


def test_note_sizes_and_truncation_count_bytes() -> None:
    body = NOTES._body(_note("é" * 10), [BodyPreference(type=1, truncation_size=5)])
    assert _tag(body, "EstimatedDataSize") == "20"  # bytes, not 10 characters
    assert _tag(body, "Truncated") == "1"
    assert _tag(body, "Data") == "éé"  # 4 of the 5 bytes: no half character


def test_note_honours_the_whole_preference_list() -> None:
    plain, html = _note("a\nb", 1), _note("<p>a</p>", 2)
    both = [BodyPreference(type=2), BodyPreference(type=1)]
    assert _tag(NOTES._body(plain, both), "Type") == "1"  # the stored format when listed
    assert _tag(NOTES._body(html, both), "Type") == "2"
    assert _tag(NOTES._body(plain, [BodyPreference(type=4), BodyPreference(type=3)]), "Type") == "3"
    assert _tag(NOTES._body(plain, [BodyPreference(type=4)]), "Type") == "1"
    # each type's own TruncationSize applies to the type served
    sized = [
        BodyPreference(type=2, truncation_size=1000),
        BodyPreference(type=1, truncation_size=2),
    ]
    served = NOTES._body(plain, sized)
    assert _tag(served, "Data") == "a\n" and _tag(served, "Truncated") == "1"


def test_a_change_cannot_turn_a_note_into_another_class() -> None:
    item = _note("keep")
    change = Element("AirSync", "ApplicationData")
    change.add(Element("Notes", "MessageClass", text="IPM.Appointment"))
    change.add(Element("Notes", "Subject", text="renamed"))
    with pytest.raises(UnsupportedChangeError):
        NOTES.update(cast(Session, None), item, change)
    assert item.message_class == "IPM.StickyNote" and item.subject == "n"  # nothing applied
    assert for_folder("IPF.StickyNote") is NOTES


def test_an_item_with_no_text_is_not_given_an_empty_html_document() -> None:
    """Converting nothing gives nothing: no Data, size 0."""
    for native in (1, 2):
        for body_type in (1, 2):
            body = _body(_mail(native=native, body=""), BodyPreference(type=body_type), mail=False)
            assert _tag(body, "EstimatedDataSize") == "0" and body.find("Data") is None
