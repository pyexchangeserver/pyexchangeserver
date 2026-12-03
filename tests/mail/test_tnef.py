"""TNEF (winmail.dat) decoding and unwrapping -- ``pyexchangeserver.content.tnef``.

Every stream is built in the test from the wire layout (``tnef_builder``): no captured samples.
"""

from __future__ import annotations

import contextlib
import random
import struct

import pytest

import tnef_builder as tb
from pyexchangeserver.content import tnef as tnef_module
from pyexchangeserver.content.mime import ParsedAttachment, ParsedMessage
from pyexchangeserver.content.tnef import (
    TnefError,
    decode_tnef,
    decompress_rtf,
    is_tnef,
    rtf_to_text,
    unwrap_tnef,
)

# --------------------------------------------------------------------------- #
# decode_tnef: attachments
# --------------------------------------------------------------------------- #


def test_one_attachment() -> None:
    contents = decode_tnef(tb.tnef(tb.file_attachment("report.pdf", b"%PDF-1.4 body")))

    (file,) = contents.files
    assert (file.name, file.content, file.content_type) == (
        "report.pdf",
        b"%PDF-1.4 body",
        "application/pdf",
    )
    assert contents.skipped == 0
    assert contents.body_text is contents.body_html is contents.rtf is None


def test_several_attachments_keep_their_order_and_bytes() -> None:
    blobs = {
        "a.txt": b"alpha",
        "b.png": b"\x89PNG\r\n\x1a\n" + bytes(range(256)),
        "c.csv": b"1,2\n",
    }
    stream = tb.tnef(*(tb.file_attachment(name, data) for name, data in blobs.items()))

    contents = decode_tnef(stream)

    assert [(f.name, f.content) for f in contents.files] == list(blobs.items())
    assert [f.content_type for f in contents.files] == ["text/plain", "image/png", "text/csv"]


def test_binary_content_keeps_trailing_nul_bytes() -> None:
    # Office files are padded with zeros to a sector boundary; they are part of the file.
    data = b"PK\x03\x04" + b"x" * 10 + b"\x00" * 6
    (file,) = decode_tnef(tb.tnef(tb.file_attachment("sheet.xlsx", data))).files
    assert file.content == data


def test_unicode_and_narrow_file_names() -> None:
    stream = tb.tnef(
        tb.file_attachment("Übersicht – 日本語.txt", b"u"),
        tb.file_attachment("café.txt", b"n", unicode_name=False),
        codepage=1252,
    )

    names = [f.name for f in decode_tnef(stream).files]

    assert names == ["Übersicht – 日本語.txt", "café.txt"]


def test_narrow_names_follow_the_oem_code_page() -> None:
    stream = tb.tnef(
        tb.raw_attachment(
            tb.prop_string8(tb.PR_ATTACH_LONG_FILENAME, "привет.txt", "cp1251"),
            tb.prop_long(tb.PR_ATTACH_METHOD, 1),
            tb.prop_binary(tb.PR_ATTACH_DATA, b"x"),
        ),
        codepage=1251,
    )
    assert [f.name for f in decode_tnef(stream).files] == ["привет.txt"]


def test_name_falls_back_to_short_name_title_then_display_name() -> None:
    short_only = tb.raw_attachment(
        tb.prop_string8(tb.PR_ATTACH_FILENAME, "SHORT.TXT"),
        tb.prop_binary(tb.PR_ATTACH_DATA, b"1"),
    )
    title_only = tb.legacy_attachment("legacy.doc", b"2")
    display_only = tb.raw_attachment(
        tb.prop_unicode(tb.PR_DISPLAY_NAME, "shown.jpg"), tb.prop_binary(tb.PR_ATTACH_DATA, b"3")
    )
    nameless = tb.raw_attachment(tb.prop_binary(tb.PR_ATTACH_DATA, b"4"))

    files = decode_tnef(tb.tnef(short_only, title_only, display_only, nameless)).files

    assert [(f.name, f.content, f.content_type) for f in files] == [
        ("SHORT.TXT", b"1", "text/plain"),
        ("legacy.doc", b"2", "application/msword"),
        ("shown.jpg", b"3", "image/jpeg"),
        ("attachment", b"4", "application/octet-stream"),
    ]


def test_legacy_attachment_attributes() -> None:
    (file,) = decode_tnef(tb.tnef(tb.legacy_attachment("notes.txt", b"old school"))).files
    assert (file.name, file.content) == ("notes.txt", b"old school")


def test_mime_tag_wins_unless_generic() -> None:
    stream = tb.tnef(
        tb.file_attachment("data.bin", b"1", mime_tag="application/x-custom"),
        tb.file_attachment("page.html", b"2", mime_tag="application/octet-stream"),
        tb.file_attachment("weird.txt", b"3", mime_tag="not a type"),
    )

    types = [f.content_type for f in decode_tnef(stream).files]

    assert types == ["application/x-custom", "text/html", "text/plain"]


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ("../../etc/passwd", "passwd"),
        ("C:\\Users\\bob\\Desktop\\plan.docx", "plan.docx"),
        ("evil\r\nname.txt", "evilname.txt"),
        ("..", "attachment"),
        ("   ", "attachment"),
        ("a" * 400 + ".pdf", "a" * 251 + ".pdf"),
    ],
)
def test_file_names_are_made_safe(given: str, expected: str) -> None:
    (file,) = decode_tnef(tb.tnef(tb.file_attachment(given, b"x"))).files
    assert file.name == expected


def test_embedded_messages_and_ole_objects_are_counted_not_extracted() -> None:
    embedded = tb.raw_attachment(
        tb.prop_unicode(tb.PR_ATTACH_LONG_FILENAME, "forwarded.msg"),
        tb.prop_long(tb.PR_ATTACH_METHOD, 5),
        tb.prop_object(tb.PR_ATTACH_DATA, b"\x07\x03\x02\x00" + b"nested tnef"),
    )
    ole = tb.raw_attachment(
        tb.prop_long(tb.PR_ATTACH_METHOD, 6), tb.prop_object(tb.PR_ATTACH_DATA, b"ole storage")
    )
    no_data = tb.raw_attachment(tb.prop_unicode(tb.PR_ATTACH_LONG_FILENAME, "ghost.txt"))

    contents = decode_tnef(tb.tnef(embedded, tb.file_attachment("real.txt", b"kept"), ole, no_data))

    assert [f.name for f in contents.files] == ["real.txt"]
    assert contents.skipped == 3


def test_properties_past_the_ones_we_read_are_walked_correctly() -> None:
    # Named, multi-valued, boolean and long properties before the data must not derail the walk.
    attachment = tb.raw_attachment(
        tb.prop_named_binary(0xAB, "x-custom-name", b"\x01\x02\x03"),
        tb.prop_short_multi(0x7777, [1, 2, 3]),
        tb.prop_boolean(0x7FFE, True),
        tb.prop_long(0x0E21, 7),
        tb.prop_unicode(tb.PR_ATTACH_LONG_FILENAME, "after.txt"),
        tb.prop_binary(tb.PR_ATTACH_DATA, b"found me"),
    )

    (file,) = decode_tnef(tb.tnef(attachment)).files

    assert (file.name, file.content) == ("after.txt", b"found me")


def test_trailing_garbage_and_a_missing_final_checksum_are_tolerated() -> None:
    stream = tb.tnef(tb.file_attachment("x.txt", b"data"))

    assert decode_tnef(stream + b"\x00\x01\x02").files[0].content == b"data"
    assert decode_tnef(stream[:-2]).files[0].content == b"data"  # last checksum cut off


# --------------------------------------------------------------------------- #
# decode_tnef: bodies
# --------------------------------------------------------------------------- #


def test_html_body_uses_the_declared_internet_code_page() -> None:
    html = "<html><body><p>Grüße – café</p></body></html>"
    stream = tb.tnef(
        message_props=[
            tb.prop_binary(tb.PR_BODY_HTML, html.encode("cp1252", errors="replace")),
            tb.prop_long(tb.PR_INTERNET_CPID, 1252),
        ]
    )
    assert decode_tnef(stream).body_html == "<html><body><p>Grüße – café</p></body></html>"

    utf8 = tb.tnef(
        message_props=[
            tb.prop_binary(tb.PR_BODY_HTML, html.encode("utf-8")),
            tb.prop_long(tb.PR_INTERNET_CPID, 65001),
        ]
    )
    assert decode_tnef(utf8).body_html == html


def test_html_without_a_declared_code_page_is_utf8_when_it_is_valid_utf8() -> None:
    html = "<p>日本語 ✓</p>"
    stream = tb.tnef(message_props=[tb.prop_binary(tb.PR_BODY_HTML, html.encode("utf-8"))])
    assert decode_tnef(stream).body_html == html


def test_plain_body_unicode_string8_and_legacy() -> None:
    assert (
        decode_tnef(tb.tnef(message_props=[tb.prop_unicode(tb.PR_BODY, "Grüße 日本")])).body_text
        == "Grüße 日本"
    )
    assert (
        decode_tnef(tb.tnef(message_props=[tb.prop_string8(tb.PR_BODY, "plain text")])).body_text
        == "plain text"
    )
    assert decode_tnef(tb.tnef(legacy_body=b"legacy body\x00")).body_text == "legacy body"


def test_a_blank_body_is_no_body() -> None:
    stream = tb.tnef(message_props=[tb.prop_unicode(tb.PR_BODY, " \r\n ")])
    assert decode_tnef(stream).body_text is None


def test_rtf_is_only_decompressed_when_there_is_no_other_body() -> None:
    rtf = tb.prop_binary(tb.PR_RTF_COMPRESSED, tb.rtf_stored(tb.HELLO_RTF))

    only_rtf = decode_tnef(tb.tnef(message_props=[rtf]))
    with_text = decode_tnef(tb.tnef(message_props=[rtf, tb.prop_unicode(tb.PR_BODY, "hi")]))

    assert only_rtf.rtf == tb.HELLO_RTF
    assert with_text.rtf is None and with_text.body_text == "hi"


def test_a_corrupt_rtf_body_does_not_cost_the_attachments() -> None:
    stream = tb.tnef(
        tb.file_attachment("keep.txt", b"keep"),
        message_props=[tb.prop_binary(tb.PR_RTF_COMPRESSED, b"\x01\x02\x03")],
    )
    contents = decode_tnef(stream)
    assert contents.rtf is None and [f.name for f in contents.files] == ["keep.txt"]


# --------------------------------------------------------------------------- #
# RTF
# --------------------------------------------------------------------------- #


def test_lzfu_with_back_references_decompresses() -> None:
    assert decompress_rtf(tb.HELLO_RTF_LZFU) == tb.HELLO_RTF


@pytest.mark.parametrize("size", [0, 1, 7, 8, 9, 100, 5000])
def test_lzfu_literal_streams_decompress(size: int) -> None:
    data = bytes((i * 7) % 251 for i in range(size))
    assert decompress_rtf(tb.rtf_literal(data)) == data
    assert decompress_rtf(tb.rtf_stored(data)) == data


def test_lzfu_output_is_capped() -> None:
    with pytest.raises(TnefError, match="too large"):
        decompress_rtf(tb.rtf_literal(b"x" * 2000), limit=1000)


@pytest.mark.parametrize("data", [b"", b"short", b"\x00" * 16, b"\x10\x00\x00\x00" + b"\x00" * 12])
def test_lzfu_rejects_what_is_not_rtf_compression(data: bytes) -> None:
    with pytest.raises(TnefError):
        decompress_rtf(data)


def test_rtf_to_text_keeps_text_and_paragraphs() -> None:
    rtf = (
        rb"{\rtf1\ansi{\fonttbl{\f0 Arial;}}{\colortbl;\red0\green0\blue0;}"
        rb"\pard Hello\par World\tab!\par}"
    )
    assert rtf_to_text(rtf) == "Hello\nWorld\t!"


def test_rtf_to_text_escapes_and_unicode() -> None:
    # \'e9 is a cp1252 byte; \uN (signed 16-bit) is followed by \ucN fallback characters, which are
    # dropped; U+1F600 arrives as a surrogate pair of two \u escapes.
    rtf = rb"{\rtf1\ansi\ansicpg1252\uc1 caf\'e9 \u8364?5 \u26085?\u-10179?\u-8704? \'93q\'94\par}"
    assert rtf_to_text(rtf) == "café €5 日\U0001f600 “q”"


def test_rtf_to_text_drops_hidden_destinations_and_binary() -> None:
    # \bin5 announces five raw bytes (here brace-and-letter noise that would unbalance the groups
    # and leak a "Z" if they were parsed as RTF); \* groups and the info/pict groups are dropped.
    rtf = (
        rb"{\rtf1{\*\generator Hidden;}{\info{\title Secret}}{\pict\bin5 }}}Z!}"
        rb"Body{\*\htmltag <b>}\htmlrtf text\htmlrtf0 here\'e9}"
    )
    assert rtf_to_text(rtf) == "Bodytexthereé"


def test_rtf_to_text_nesting_is_bounded() -> None:
    with pytest.raises(TnefError, match="deeply"):
        rtf_to_text(b"{" * 10_000 + b"text")


def test_rtf_to_text_of_an_unbalanced_document_does_not_loop_or_raise() -> None:
    assert rtf_to_text(b"}}}}\\par text{{") == "text"


# --------------------------------------------------------------------------- #
# Hostile and malformed input
# --------------------------------------------------------------------------- #


def test_signature_and_length_checks() -> None:
    with pytest.raises(TnefError, match="not a TNEF"):
        decode_tnef(b"")
    with pytest.raises(TnefError, match="not a TNEF"):
        decode_tnef(b"\x78\x9f\x3e\x23\x00\x00")
    with pytest.raises(TnefError, match="not a TNEF"):
        decode_tnef(b"\x78\x9f\x3e\x22tnef-blob"[:5])


def test_a_few_stray_bytes_after_the_header_are_ignored() -> None:
    # Fewer bytes than one attribute: trailing garbage, so a valid signature and nothing else.
    assert decode_tnef(b"\x78\x9f\x3e\x22\x00\x00tnef-blob").files == []


def test_an_enormous_property_count_ends_at_once() -> None:
    # tnefparse spins on this 31-byte stream (a 2**32-iteration loop); here it is a counted error.
    block = struct.pack("<I", 0xFFFFFFFF)
    stream = struct.pack("<IH", tb.SIGNATURE, 1) + tb.attribute(
        tb.LVL_MESSAGE, tb.ATT_MAPI_PROPS, block
    )
    with pytest.raises(TnefError, match="property count"):
        decode_tnef(stream)


def test_an_enormous_multivalue_count_ends_at_once() -> None:
    block = struct.pack("<I", 1) + struct.pack("<HHI", tb.PT_SHORT | 0x1000, 0x1234, 0xFFFFFFF0)
    stream = struct.pack("<IH", tb.SIGNATURE, 1) + tb.attribute(
        tb.LVL_MESSAGE, tb.ATT_MAPI_PROPS, block
    )
    with pytest.raises(TnefError, match="truncated property"):
        decode_tnef(stream)


def test_an_enormous_value_count_or_length_ends_at_once() -> None:
    for count, length in ((0x7FFFFFFF, 4), (1, 0xFFFFFFF0)):
        block = struct.pack("<IHHII", 1, tb.PT_BINARY, 0x1234, count, length)
        stream = struct.pack("<IH", tb.SIGNATURE, 1) + tb.attribute(
            tb.LVL_ATTACHMENT, tb.ATT_ATTACH_RENDDATA, b"\x00" * 14
        )
        stream += tb.attribute(tb.LVL_ATTACHMENT, tb.ATT_ATTACHMENT, block)
        with pytest.raises(TnefError):
            decode_tnef(stream)


def test_an_attribute_longer_than_the_stream_is_an_error() -> None:
    stream = struct.pack("<IH", tb.SIGNATURE, 1) + struct.pack("<BHHI", 1, 0x9003, 6, 5000) + b"xx"
    with pytest.raises(TnefError, match="truncated"):
        decode_tnef(stream)


def test_unknown_property_types_fail_safe() -> None:
    # PT_NULL is not modelled (trailing zeros keep the block as long as a property needs to be).
    block = struct.pack("<I", 1) + struct.pack("<HHI", 0x0001, 0x1234, 0)
    stream = struct.pack("<IH", tb.SIGNATURE, 1) + tb.attribute(
        tb.LVL_MESSAGE, tb.ATT_MAPI_PROPS, block
    )
    with pytest.raises(TnefError, match="unsupported"):
        decode_tnef(stream)


def test_too_many_attributes_is_an_error() -> None:
    filler = tb.attribute(tb.LVL_MESSAGE, 0x7777, b"")
    stream = struct.pack("<IH", tb.SIGNATURE, 1) + filler * (tnef_module.MAX_OBJECTS + 1)
    with pytest.raises(TnefError, match="too many attributes"):
        decode_tnef(stream)
    ok = struct.pack("<IH", tb.SIGNATURE, 1) + filler * tnef_module.MAX_OBJECTS
    assert decode_tnef(ok).files == []


def test_too_many_attachments_is_an_error() -> None:
    parts = [tb.file_attachment(f"f{i}.txt", b"x") for i in range(tnef_module.MAX_ATTACHMENTS + 1)]
    with pytest.raises(TnefError, match="too many attachments"):
        decode_tnef(tb.tnef(*parts))
    assert len(decode_tnef(tb.tnef(*parts[:-1])).files) == tnef_module.MAX_ATTACHMENTS


def test_an_oversized_part_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tnef_module, "MAX_TNEF_BYTES", 64)
    with pytest.raises(TnefError, match="too large"):
        decode_tnef(tb.tnef(tb.file_attachment("big.bin", b"x" * 100)))


def test_mutated_streams_only_ever_raise_tnef_error() -> None:
    base = tb.tnef(
        tb.file_attachment("one.txt", b"first"),
        tb.file_attachment("two.pdf", b"%PDF second", mime_tag="application/pdf"),
        tb.legacy_attachment("three.doc", b"third"),
        message_props=[
            tb.prop_binary(tb.PR_BODY_HTML, b"<p>hi</p>"),
            tb.prop_binary(tb.PR_RTF_COMPRESSED, tb.rtf_stored(tb.HELLO_RTF)),
            tb.prop_long(tb.PR_INTERNET_CPID, 65001),
        ],
    )
    rng = random.Random(20261012)
    for _ in range(600):
        mutated = bytearray(base)
        for _flip in range(rng.randint(1, 6)):
            mutated[rng.randrange(len(mutated))] = rng.randrange(256)
        if rng.random() < 0.3:
            del mutated[rng.randrange(len(mutated)) :]
        with contextlib.suppress(TnefError):  # any other exception type fails the test
            decode_tnef(bytes(mutated))


# --------------------------------------------------------------------------- #
# unwrap_tnef on a parsed message
# --------------------------------------------------------------------------- #


def _tnef_part(stream: bytes, name: str = "winmail.dat") -> ParsedAttachment:
    return ParsedAttachment(name, "application/ms-tnef", None, False, stream)


def _message(*attachments: ParsedAttachment, text: str | None = "A body.") -> ParsedMessage:
    parsed = ParsedMessage()
    parsed.set_body(text, None)
    parsed.attachments = list(attachments)
    return parsed


def test_is_tnef_by_type_or_name() -> None:
    assert is_tnef(ParsedAttachment("x", "application/ms-tnef", None, False, b""))
    assert is_tnef(ParsedAttachment("x", "application/vnd.ms-tnef", None, False, b""))
    assert is_tnef(ParsedAttachment("WinMail.DAT", "application/octet-stream", None, False, b""))
    assert not is_tnef(ParsedAttachment("a.pdf", "application/pdf", None, False, b""))


def test_the_tnef_part_is_replaced_by_its_files_and_the_body_is_untouched() -> None:
    before = ParsedAttachment("cover.pdf", "application/pdf", None, False, b"%PDF")
    after = ParsedAttachment("end.txt", "text/plain", None, False, b"end")
    part = _tnef_part(
        tb.tnef(
            tb.file_attachment("a.docx", b"A", mime_tag="application/msword"),
            tb.file_attachment("b.png", b"B"),
            message_props=[tb.prop_unicode(tb.PR_BODY, "TNEF text must not replace the body")],
        )
    )
    parsed = _message(before, part, after, text="The real body.")

    outcome = unwrap_tnef(parsed)

    assert [(a.name, a.content) for a in parsed.attachments] == [
        ("cover.pdf", b"%PDF"),
        ("a.docx", b"A"),
        ("b.png", b"B"),
        ("end.txt", b"end"),
    ]
    assert parsed.body_text == "The real body." and parsed.native_body_type == 1
    assert (outcome.unwrapped, outcome.extracted, outcome.opaque) == (1, 2, [])


def test_an_empty_body_takes_the_tnef_html() -> None:
    part = _tnef_part(
        tb.tnef(
            tb.file_attachment("a.txt", b"A"),
            message_props=[
                tb.prop_binary(tb.PR_BODY_HTML, b"<p>Rich <b>html</b></p>"),
                tb.prop_unicode(tb.PR_BODY, "plain alternative"),
            ],
        )
    )
    parsed = _message(part, text="  \r\n")

    unwrap_tnef(parsed)

    assert parsed.native_body_type == 2
    assert parsed.body_html == "<p>Rich <b>html</b></p>"
    assert parsed.body_preview == "plain alternative"


def test_an_empty_body_takes_the_tnef_plain_text_when_there_is_no_html() -> None:
    part = _tnef_part(
        tb.tnef(
            tb.file_attachment("a.txt", b"A"),
            message_props=[tb.prop_unicode(tb.PR_BODY, "Just text.")],
        )
    )
    parsed = _message(part, text=None)

    unwrap_tnef(parsed)

    assert (parsed.native_body_type, parsed.body_text, parsed.body_preview) == (
        1,
        "Just text.",
        "Just text.",
    )


def test_an_rtf_only_body_becomes_plain_text() -> None:
    part = _tnef_part(
        tb.tnef(
            tb.file_attachment("a.txt", b"A"),
            message_props=[tb.prop_binary(tb.PR_RTF_COMPRESSED, tb.HELLO_RTF_LZFU)],
        )
    )
    parsed = _message(part, text="")

    unwrap_tnef(parsed)

    assert (parsed.native_body_type, parsed.body_text) == (1, "hello world")
    assert [a.name for a in parsed.attachments] == ["a.txt"]  # no stray message.rtf


def test_an_rtf_with_no_text_is_kept_as_message_rtf() -> None:
    picture_only = rb"{\rtf1\ansi{\pict\pngblip 89504e47}}"
    part = _tnef_part(
        tb.tnef(message_props=[tb.prop_binary(tb.PR_RTF_COMPRESSED, tb.rtf_stored(picture_only))])
    )
    parsed = _message(part, text="")

    outcome = unwrap_tnef(parsed)

    (rtf,) = parsed.attachments
    assert (rtf.name, rtf.content_type, rtf.content) == (
        "message.rtf",
        "application/rtf",
        picture_only,
    )
    assert not parsed.body_text and outcome.extracted == 1


def test_rtf_only_body_with_no_attachments_replaces_the_part() -> None:
    part = _tnef_part(
        tb.tnef(message_props=[tb.prop_binary(tb.PR_RTF_COMPRESSED, tb.HELLO_RTF_LZFU)])
    )
    parsed = _message(part, text=None)

    outcome = unwrap_tnef(parsed)

    assert parsed.attachments == [] and parsed.body_text == "hello world"
    assert outcome.unwrapped == 1


def test_a_tnef_with_nothing_to_take_stays_as_it_is() -> None:
    # A rich-text body next to a real text body and no attachments: nothing to gain, so the part
    # is left exactly as before.
    part = _tnef_part(
        tb.tnef(message_props=[tb.prop_binary(tb.PR_RTF_COMPRESSED, tb.HELLO_RTF_LZFU)])
    )
    parsed = _message(part, text="Already have a body.")

    outcome = unwrap_tnef(parsed)

    assert parsed.attachments == [part]
    assert outcome.unwrapped == 0 and outcome.opaque == [(part, "nothing to take")]


def test_an_embedded_message_keeps_the_original_part_beside_the_files() -> None:
    embedded = tb.raw_attachment(
        tb.prop_long(tb.PR_ATTACH_METHOD, 5), tb.prop_object(tb.PR_ATTACH_DATA, b"nested")
    )
    part = _tnef_part(tb.tnef(tb.file_attachment("a.txt", b"A"), embedded))
    parsed = _message(part)

    unwrap_tnef(parsed)

    assert [a.name for a in parsed.attachments] == ["winmail.dat", "a.txt"]
    assert parsed.attachments[0] is part


@pytest.mark.parametrize(
    "content",
    [
        b"\x78\x9f\x3e\x22tnef-blob",  # a signature, then nonsense
        b"not tnef at all",
        b"",
        tb.tnef(tb.file_attachment("a.txt", b"x"))[:-30],  # cut off mid-attribute
    ],
)
def test_undecodable_parts_stay_opaque_with_a_reason(content: bytes) -> None:
    part = _tnef_part(content)
    parsed = _message(part)

    outcome = unwrap_tnef(parsed)

    assert parsed.attachments == [part]
    assert outcome.unwrapped == 0
    ((stayed, reason),) = outcome.opaque
    assert stayed is part
    # The reason is a short fixed phrase, never a piece of the message.
    assert reason in {"not a TNEF stream", "truncated attribute", "nothing to take"}


def test_a_decoder_bug_is_contained(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(data: bytes, *, max_attachments: int) -> None:
        raise RuntimeError("secret message content")

    monkeypatch.setattr(tnef_module, "decode_tnef", boom)
    part = _tnef_part(b"whatever")
    parsed = _message(part)

    outcome = unwrap_tnef(parsed)

    assert parsed.attachments == [part]
    assert outcome.opaque == [(part, "decoder error RuntimeError")]  # the type, not the message


def test_the_attachment_budget_is_shared_by_all_tnef_parts() -> None:
    def many(count: int) -> ParsedAttachment:
        return _tnef_part(tb.tnef(*(tb.file_attachment(f"f{i}.txt", b"x") for i in range(count))))

    first, second = many(60), many(60)
    parsed = _message(first, second)

    outcome = unwrap_tnef(parsed)

    assert outcome.extracted == 60  # the second part would take the total past the cap
    assert len(parsed.attachments) == 61 and parsed.attachments[-1] is second
    assert outcome.opaque == [(second, "too many attachments")]


def test_non_tnef_attachments_pass_through_untouched() -> None:
    pdf = ParsedAttachment("a.pdf", "application/pdf", None, False, b"%PDF")
    parsed = _message(pdf)

    outcome = unwrap_tnef(parsed)

    assert parsed.attachments == [pdf] and outcome.unwrapped == 0 and outcome.opaque == []
