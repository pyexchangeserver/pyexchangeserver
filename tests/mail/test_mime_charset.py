"""CJK/Thai charset candidate-chain decoding in ``content.mime``.

Mainstream CJK mail is routinely mislabeled with the strict *subset* codec name
(``gb2312`` for GB18030 bytes, ``shift_jis`` for CP932 bytes, ...): the subset
raises ``UnicodeDecodeError`` on the extension range, so the message used to fall
to latin-1 mojibake at delivery. ``_decode_text`` now expands the declared label
to a candidate chain (declared codec first, superset rescue second). These tests
pin (a) the rescue, (b) an end-to-end ``deliver()`` projection, (c) monotonicity —
correctly-labeled mail is byte-for-byte unchanged — and (d) the measured
divergence counts that make declared-first load-bearing.
"""

from __future__ import annotations

import base64

import pytest
from sqlalchemy import select

from pyexchangeserver.content.mime import _CHARSET_CANDIDATES, parse_message
from pyexchangeserver.delivery import deliver
from pyexchangeserver.store import Item, Mailbox, create_user


def _mail(charset: str, body: bytes) -> bytes:
    """A minimal text/plain RFC 5322 message with ``body`` under ``charset``.

    Base64 CTE so the raw high bytes survive the wire verbatim (``decode=True``
    hands them back untouched for ``_decode_text`` to interpret).
    """
    payload = base64.b64encode(body)
    return (
        b"From: sender@example.net\r\n"
        b"To: rcpt@example.com\r\n"
        b"Subject: charset\r\n"
        b"Message-ID: <charset@example.net>\r\n"
        b'Content-Type: text/plain; charset="' + charset.encode("ascii") + b'"\r\n'
        b"Content-Transfer-Encoding: base64\r\n\r\n" + payload + b"\r\n"
    )


def _decode(charset: str, body: bytes) -> str | None:
    return parse_message(_mail(charset, body)).body_text


# --- (a) rescue corpus: encode with the superset, label with the subset -------


def test_gb2312_labeled_gb18030_bytes_rescued() -> None:
    raw = "喆".encode("gb18030")
    with pytest.raises(UnicodeDecodeError):
        raw.decode("gb2312")  # the mislabel failure mode
    assert _decode("gb2312", raw) == "喆"


def test_shift_jis_labeled_cp932_bytes_rescued() -> None:
    raw = "①㈱".encode("cp932")
    with pytest.raises(UnicodeDecodeError):
        raw.decode("shift_jis")
    assert _decode("shift_jis", raw) == "①㈱"


def test_ks_c_5601_labeled_cp949_bytes_rescued() -> None:
    raw = b"\x8b\xb3"  # a CP949-extension Hangul; euc_kr raises on it
    with pytest.raises(UnicodeDecodeError):
        raw.decode("euc_kr")
    assert _decode("ks_c_5601-1987", raw) == raw.decode("cp949")


def test_big5_labeled_hkscs_bytes_rescued() -> None:
    raw = b"\x88\x56"  # an HKSCS sequence in the 0x87-0xA0 lead range; big5 raises
    with pytest.raises(UnicodeDecodeError):
        raw.decode("big5")
    assert _decode("big5", raw) == raw.decode("big5hkscs")


def test_windows_874_labeled_thai_rescued() -> None:
    # windows-874 is a LookupError today; the chain resolves it to cp874, which
    # renders 0x80 -> € and 0x85 -> ….
    assert _decode("windows-874", b"\x80\x85") == "€…"


def test_tis_620_labeled_thai_behavior_change() -> None:
    # The one deliberate behavior change: tis-620 silently decodes 0x80/0x85 to C1
    # controls; cp874-first now renders them as glyphs.
    assert _decode("tis-620", b"\x80\x85") == "€…"


# --- (b) end-to-end: the delivery-time projection is what the protocols serve --


@pytest.fixture
def mailbox(session) -> Mailbox:
    user = create_user(session, "alice@example.com", "pw", display_name="Alice")
    box = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
    assert box is not None
    return box


def test_deliver_projects_rescued_charset(session, mailbox: Mailbox) -> None:
    item = deliver(session, mailbox, _mail("gb2312", "喆".encode("gb18030")))
    stored = session.scalar(select(Item).where(Item.mailbox_id == mailbox.id, Item.mid == item.mid))
    assert stored is not None
    assert "喆" in (stored.body or "")


# --- (c) monotonicity: correctly-labeled mail is unchanged (declared-first) ----


def test_big5_eten_kana_still_decodes_kana_not_circled_digit() -> None:
    # The reason this is a chain, not a superset-first alias: big5 stays first, so
    # ETEN kana never regress to big5hkscs circled digits.
    assert _decode("big5", b"\xc6\xa4") == "々"


def test_shift_jis_wave_dash_frozen() -> None:
    assert _decode("shift_jis", b"\x81\x60") == "〜"


def test_tis_620_undefined_cp874_byte_falls_back() -> None:
    # 0x81 is undefined in cp874 (raises), so tis_620 (second) still handles it —
    # today's output survives for the bytes cp874 does not define.
    assert _decode("tis-620", b"\x81") == "\x81"


def test_utf8_labeled_utf8_unchanged() -> None:
    assert _decode("utf-8", "héllo".encode()) == "héllo"


def test_unmapped_label_passes_through() -> None:
    assert _decode("cp932", "①".encode("cp932")) == "①"


def test_nonsense_label_falls_to_latin1() -> None:
    assert _decode("x-nonsense", b"\xff") == "ÿ"


# --- (d) divergence freeze: WHY declared-first is load-bearing -----------------

#: (base, rescue) -> (both-decode-but-differ, base-decodes-rescue-raises) over all
#: 1- and 2-byte high-bit sequences. Measured in the Python 3.12 venv; a future
#: reorder that put the superset first would surface exactly these divergences.
_DIVERGENCE = {
    ("gb2312", "gb18030"): (2, 0),
    ("gbk", "gb18030"): (0, 0),
    ("shift_jis", "cp932"): (6, 0),
    ("euc_kr", "cp949"): (0, 0),
    ("big5", "big5hkscs"): (243, 6),
}


def _divergence(base: str, rescue: str) -> tuple[int, int]:
    diff = raises = 0
    seqs = [bytes([b]) for b in range(0x80, 0x100)]
    seqs += [bytes([b1, b2]) for b1 in range(0x80, 0x100) for b2 in range(0x100)]
    for s in seqs:
        try:
            decoded_base = s.decode(base, errors="strict")
        except (LookupError, UnicodeDecodeError):
            continue
        try:
            decoded_rescue = s.decode(rescue, errors="strict")
        except (LookupError, UnicodeDecodeError):
            raises += 1
            continue
        if decoded_base != decoded_rescue:
            diff += 1
    return diff, raises


@pytest.mark.parametrize(("pair", "expected"), list(_DIVERGENCE.items()))
def test_divergence_counts_frozen(pair: tuple[str, str], expected: tuple[int, int]) -> None:
    assert _divergence(*pair) == expected


def test_divergence_exemplars() -> None:
    assert b"\xa1\xa4".decode("gb2312") == "・"
    assert b"\xa1\xa4".decode("gb18030") == "·"
    assert b"\x81\x60".decode("shift_jis") == "〜"
    assert b"\x81\x60".decode("cp932") == "～"
    assert b"\xc6\xa4".decode("big5") == "々"
    assert b"\xc6\xa4".decode("big5hkscs") == "④"


def test_candidate_table_shape() -> None:
    # Declared codec first everywhere except the Thai family (cp874 first).
    assert _CHARSET_CANDIDATES["gb2312"] == ("gb2312", "gb18030")
    assert _CHARSET_CANDIDATES["shift_jis"] == ("shift_jis", "cp932")
    assert _CHARSET_CANDIDATES["euc_kr"] == ("euc_kr", "cp949")
    assert _CHARSET_CANDIDATES["big5"] == ("big5", "big5hkscs")
    assert _CHARSET_CANDIDATES["tis-620"] == ("cp874", "tis_620")
    assert _CHARSET_CANDIDATES["windows-874"] == ("cp874", "tis_620")
