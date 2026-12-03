"""WBXML codec tests, anchored on the [MS-ASWBXML] section-3 golden example."""

from __future__ import annotations

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from pyexchangeserver.eas.codepages import CODE_PAGE_NAMESPACES, CODE_PAGE_TOKENS
from pyexchangeserver.eas.wbxml import Element, decode, encode

# The exact WBXML from [MS-ASWBXML] section 3: a Sync response creating a contact,
# exercising the AirSync, AirSyncBase, and Contacts code pages plus SWITCH_PAGE.
GOLDEN_HEX = (
    "03 01 6A 00 45 5C 4F 50 03 43 6F 6E 74 61 63 74 73 00 01 4B 03 32 00 01 52 03 32 00 01 4E 03 "
    "31 00 01 56 47 4D 03 32 3A 31 00 01 5D 00 11 4A 46 03 31 00 01 4C 03 30 00 01 4D 03 31 00 01 "
    "01 00 01 5E 03 46 75 6E 6B 2C 20 44 6F 6E 00 01 5F 03 44 6F 6E 00 01 69 03 46 75 6E 6B 00 01 "
    "00 11 56 03 31 00 01 01 01 01 01 01 01"
)
GOLDEN = bytes.fromhex(GOLDEN_HEX.replace(" ", ""))


def _golden_tree() -> Element:
    sync = Element("AirSync", "Sync")
    coll = sync.add(Element("AirSync", "Collections")).add(Element("AirSync", "Collection"))
    coll.add(Element("AirSync", "Class", text="Contacts"))
    coll.add(Element("AirSync", "SyncKey", text="2"))
    coll.add(Element("AirSync", "CollectionId", text="2"))
    coll.add(Element("AirSync", "Status", text="1"))
    add = coll.add(Element("AirSync", "Commands")).add(Element("AirSync", "Add"))
    add.add(Element("AirSync", "ServerId", text="2:1"))
    appdata = add.add(Element("AirSync", "ApplicationData"))
    body = appdata.add(Element("AirSyncBase", "Body"))
    body.add(Element("AirSyncBase", "Type", text="1"))
    body.add(Element("AirSyncBase", "EstimatedDataSize", text="0"))
    body.add(Element("AirSyncBase", "Truncated", text="1"))
    appdata.add(Element("Contacts", "FileAs", text="Funk, Don"))
    appdata.add(Element("Contacts", "FirstName", text="Don"))
    appdata.add(Element("Contacts", "LastName", text="Funk"))
    appdata.add(Element("AirSyncBase", "NativeBodyType", text="1"))
    return sync


def test_encode_matches_golden_bytes() -> None:
    assert encode(_golden_tree()).hex() == GOLDEN.hex()


def test_decode_matches_golden_tree() -> None:
    assert decode(GOLDEN) == _golden_tree()


def test_golden_roundtrip() -> None:
    assert encode(decode(GOLDEN)) == GOLDEN


def test_empty_element_has_no_content_bit_or_end() -> None:
    # A content-less element encodes as a bare token (no 0x40 bit, no END).
    doc = encode(Element("AirSync", "Sync", children=[Element("AirSync", "MoreAvailable")]))
    # header(4) + Sync-with-content + MoreAvailable(bare) + END(Sync)
    assert doc == bytes([0x03, 0x01, 0x6A, 0x00, 0x45, 0x14, 0x01])


def test_opaque_data_roundtrips() -> None:
    payload = bytes(range(256))
    tree = Element("AirSync", "Sync", children=[Element("ItemOperations", "Data", data=payload)])
    assert decode(encode(tree)).children[0].data == payload


def test_decode_tolerates_unknown_tag_token() -> None:
    # An unknown token does not abort the decode; it surfaces as a placeholder
    # element so a command's schema check can still run (FolderSync -> Status
    # 102 for an out-of-schema child, [MS-ASCMD] S21_TC07). Here: FolderSync on
    # page 7 with an unknown token 0xFF (content) wrapping the text "0".
    body = (
        bytes([0x03, 0x01, 0x6A, 0x00, 0x00, 0x07, 0x56, 0xFF, 0x03])
        + b"0\x00"
        + bytes([0x01, 0x01])
    )
    tree = decode(body)
    assert tree.ns == "FolderHierarchy" and tree.tag == "FolderSync"
    assert len(tree.children) == 1
    unknown = tree.children[0]
    assert unknown.tag != "SyncKey"  # the schema check keys on this
    assert unknown.text == "0"


def test_decode_still_raises_on_structural_corruption() -> None:
    # Tolerance is limited to unknown *tokens*; genuinely broken framing still
    # raises so the transport can answer HTTP 400.
    import pytest

    from pyexchangeserver.eas.wbxml import WbxmlError

    with pytest.raises(WbxmlError):
        decode(bytes([0x03, 0x01, 0x6A, 0x00, 0x45, 0x01, 0x01]))  # unbalanced END


def test_text_data_is_str_i_not_opaque() -> None:
    # A text Data element encodes as an inline string (STR_I, 0x03), never as
    # OPAQUE (0xC3): the Interop client strips CDATA (its OPAQUE rendering)
    # before deserializing, so a raw-MIME Type-4 body must ride as a string.
    wire = encode(Element("AirSyncBase", "Data", text="mime <17@h>"))
    assert 0x03 in wire and 0xC3 not in wire
    assert decode(wire).text == "mime <17@h>"


# --- illegal-character sanitization at the STR_I serialization boundary ----- #
#
# `_encode_element` strips characters illegal in XML 1.0 text content
# ([XML 1.0] §2.2 `Char`: #x9, #xA, #xD, #x20-#xD7FF, #xE000-#xFFFD,
# #x10000-#x10FFFF) before writing STR_I. NUL is the dangerous case: STR_I is
# NUL-terminated on the wire, so a NUL embedded in text closes the inline
# string early and every byte the encoder meant to write afterward — sibling
# elements, END tokens, the rest of the document — gets reinterpreted as WBXML
# tokens instead of string content, desyncing the decoder for the remainder of
# the document. The other illegal characters don't corrupt framing, but a
# client turning the decoded infoset into literal XML would still choke on
# them, so they're stripped the same way.


def test_nul_repro_roundtrips_without_desync() -> None:
    # The exact repro that motivated this fix: before the sanitizer, this
    # produced `03016a000002540368656c6c6f00574f524c440001`, which the module
    # could not decode (`WbxmlError: no root element decoded`) -- SMTP DATA is
    # 8-bit clean, so a NUL in an inbound Subject header reached here verbatim
    # and broke the *entire* Sync response for the client, not just one field.
    root = Element("Email", "Subject", text="hello\x00WORLD")
    wire = encode(root)
    assert decode(wire).text == "helloWORLD"


def test_nul_in_nested_element_does_not_corrupt_following_siblings() -> None:
    # The real damage is desync, not just the poisoned field: assert a sibling
    # that comes AFTER the NUL-bearing element still decodes correctly.
    coll = Element(
        "AirSync",
        "Collection",
        children=[
            Element("AirSync", "Class", text="Contacts\x00EVIL"),
            Element("AirSync", "SyncKey", text="2"),
            Element("AirSync", "CollectionId", text="7"),
        ],
    )
    decoded = decode(encode(coll))
    assert decoded.children[0].text == "ContactsEVIL"
    assert decoded.children[1].tag == "SyncKey"
    assert decoded.children[1].text == "2"
    assert decoded.children[2].tag == "CollectionId"
    assert decoded.children[2].text == "7"


def test_encode_strips_other_c0_controls() -> None:
    # Not just NUL: every C0 control other than tab/LF/CR sits outside the XML
    # 1.0 `Char` production and is stripped the same way.
    text = "a\x01b\x08c\x0bd\x0ce\x0ff\x1fg"
    wire = encode(Element("Email", "Subject", text=text))
    assert decode(wire).text == "abcdefg"


def test_encode_preserves_tab_newline_and_carriage_return() -> None:
    # Tab (#x9), LF (#xA), and CR (#xD) ARE legal `Char` and are exactly the
    # control characters real message bodies use -- they must survive intact.
    text = "line one\r\nline two\twith a tab"
    el = Element("Email", "Subject", text=text)
    wire = encode(el)
    assert decode(wire).text == text
    # True no-op: byte-identical to a naive (STR_I + utf-8 + NUL) encoding.
    assert wire.endswith(b"\x03" + text.encode("utf-8") + b"\x00\x01")


def test_encode_strips_lone_surrogate_and_noncharacters() -> None:
    # A lone surrogate can't survive a strict UTF-8 encode at all -- plain
    # `str.encode("utf-8")` raises UnicodeEncodeError -- so leaving one
    # unsanitized would crash the encoder outright (e.g. from a
    # surrogateescape-decoded byte reaching here from any upstream source).
    # U+FFFE/U+FFFF sit just past the legal #xE000-#xFFFD range and are
    # stripped too.
    text = "a\ud800b\ufffec\uffffd"
    wire = encode(Element("Email", "Subject", text=text))
    assert decode(wire).text == "abcd"


def test_encode_byte_identical_for_ordinary_text() -> None:
    # Regression fence: text with no illegal character must encode exactly as
    # it did before the sanitizer existed -- this file is on the hot path of
    # every EAS response and all four EAS interop suites depend on it.
    text = "Ordinary subject line, with punctuation!"
    wire = encode(Element("Email", "Subject", text=text))
    assert wire.endswith(b"\x03" + text.encode("utf-8") + b"\x00\x01")
    assert decode(wire).text == text


def test_sanitize_text_is_identity_for_legal_text() -> None:
    # The hot-path guarantee: a `.search()` pre-check lets text with no
    # illegal character come back as the *same string object* -- zero
    # allocation -- rather than paying for a `.sub()` pass on every element of
    # every item of every Sync response.
    from pyexchangeserver.eas.wbxml import _sanitize_text

    text = "Ordinary text: héllo\tworld\r\n — 42%"
    assert _sanitize_text(text) is text


def test_decode_raises_wbxmlerror_on_invalid_utf8_in_inline_string() -> None:
    # `_Reader.str_i` used to let a bare UnicodeDecodeError escape for a STR_I
    # whose bytes aren't valid UTF-8 -- outside the (EasQueryError, WbxmlError)
    # tuple transport.py catches, so a malformed/malicious inbound document
    # would draw an unhandled-exception 500 instead of the clean HTTP 400
    # every other structural-corruption case gets. AirSync:Sync (page 0, token
    # 0x45 = Sync|content) with an inline string holding one invalid UTF-8
    # start byte (0x80), NUL-terminated.
    import pytest

    from pyexchangeserver.eas.wbxml import WbxmlError

    body = bytes([0x03, 0x01, 0x6A, 0x00, 0x45, 0x03, 0x80, 0x00, 0x01])
    with pytest.raises(WbxmlError):
        decode(body)


# --- property-based round-trip over the real token vocabulary --------------- #

_KNOWN = [
    (CODE_PAGE_NAMESPACES[page], tag)
    for page, tokens in CODE_PAGE_TOKENS.items()
    for tag in tokens.values()
]
# `_encode_element` now sanitizes characters illegal in XML 1.0 text content
# ([XML 1.0] §2.2 — see `_ILLEGAL_XML_CHARS` in wbxml.py): the C0 controls other
# than tab/LF/CR (which includes NUL, excluded below as it always was — NUL is
# what corrupts STR_I's wire framing) plus U+FFFE/U+FFFF. `st.characters(codec=
# "utf-8")` already can't produce lone surrogates (they don't survive a strict
# UTF-8 encode), so those need no extra exclusion here. Generic round-tripping
# (`decode(encode(tree)) == tree`, below) is therefore only meaningful over text
# that is already legal XML content; the sanitization boundary itself — that an
# illegal character is stripped rather than preserved or left to corrupt framing
# — is covered by the dedicated tests further down.
_ILLEGAL_TEXT_CHARS = (
    "".join(chr(c) for c in range(0x00, 0x20) if c not in (0x09, 0x0A, 0x0D)) + "\ufffe\uffff"
)
_text = st.text(st.characters(codec="utf-8", exclude_characters=_ILLEGAL_TEXT_CHARS), max_size=40)


@st.composite
def _elements(draw: st.DrawFn, depth: int = 0) -> Element:
    ns, tag = draw(st.sampled_from(_KNOWN))
    el = Element(ns, tag)
    kind = draw(st.integers(min_value=0, max_value=3))
    if kind == 1:
        el.text = draw(_text)
    elif kind == 2:
        el.data = draw(st.binary(max_size=40))
    elif kind == 3 and depth < 3:
        for _ in range(draw(st.integers(min_value=1, max_value=3))):
            el.children.append(draw(_elements(depth + 1)))
    return el


# Hypothesis's two WALL-CLOCK checks -- the `too_slow` health check and the per-example deadline --
# measure the machine, not the property, and are switched off for this test (and only these: every
# other health check stays on, and the 100 examples and the assertion are untouched). Measured
# (set4-04): once its Unicode table is cached a whole run is ~0.25 s (~2.5 ms an example), but
# `_text`'s `st.characters(codec="utf-8", ...)` builds that table on its FIRST draw when
# `.hypothesis/unicode_data` is absent -- a fresh worktree, a new checkout, another working
# directory -- and that single draw costs ~2 s idle, several times that on the shared 2-CPU box
# under load. It trips `too_slow` ("only generated 5 valid inputs after 1.87 seconds") once, writes
# the cache, and the next run, or running the test alone, passes. Avoiding the table would mean
# replacing Hypothesis's own character distribution with a hand-made one, which changes what the
# property covers; the cost is not in the strategy, so the check is what goes.
@settings(suppress_health_check=[HealthCheck.too_slow], deadline=None)
@given(_elements())
def test_encode_decode_roundtrip(tree: Element) -> None:
    assert decode(encode(tree)) == tree


def test_token_tables_complete() -> None:
    # 608 tokens across 26 pages per [MS-ASWBXML] (incl. the 9 annotated-row
    # tokens an earlier extraction dropped); CP3 (AirNotify) intentionally empty.
    assert sum(len(v) for v in CODE_PAGE_TOKENS.values()) == 608
    assert CODE_PAGE_TOKENS[3] == {}


def test_recovered_annotated_tokens_present() -> None:
    # Rows whose tag carried a "— see note N" annotation between name and token.
    assert CODE_PAGE_TOKENS[2][0x06] == "Attachments"  # distinct from Attachment (0x05)
    assert CODE_PAGE_TOKENS[2][0x05] == "Attachment"
    assert CODE_PAGE_TOKENS[9][0x05] == "Body"
    assert CODE_PAGE_TOKENS[1][0x09] == "Body"


def test_body_tag_is_namespace_disambiguated() -> None:
    # "Body" exists on several pages; encoding must key on namespace, not name.
    contacts_body = encode(Element("Contacts", "Body", text="x"))
    email_body = encode(Element("Email", "Body", text="x"))
    assert contacts_body != email_body
    assert decode(contacts_body).ns == "Contacts"
    assert decode(email_body).ns == "Email"
