"""The fields that hold identifiers: Message-ID, In-Reply-To, References, Content-ID and the like
(``IDENTIFIER_FIELDS`` of ``content/headerguard.py``).

An answer joins its conversation at the other side when the id in it is the very id of the message
it answers. Two things kept it from that. The writers of the header guard, the standard library's
and its own, made a word too long for a line of 78 characters into encoded words, and the ids of
Microsoft 365, Outlook.com and Amazon SES are that long. And the standard library's reader cuts a
Message-ID at the first character it does not expect, so what was quoted was never sent.

What is written is read here from the bytes, with nothing decoded (``raw_fields``): this server's
own reader decodes encoded words, and has to go on doing so for the mail it stored.
"""

from __future__ import annotations

import random
from email import policy as stdlib_policy
from email.message import EmailMessage
from typing import Any

import pytest

from pyexchangeserver.content.conversation import message_id_tokens
from pyexchangeserver.content.headerguard import (
    DEFAULT_POLICY,
    SMTP_POLICY,
    fold_text,
    parse_bytes,
)
from pyexchangeserver.content.mime import parse_message
from pyexchangeserver.smtp.duplicates import message_id_of
from raw_fields import AMAZON_SES_ID, MICROSOFT_365_ID, OUTLOOK_ID, raw_fields, raw_part_fields

POLICIES = [pytest.param(DEFAULT_POLICY, id="LF"), pytest.param(SMTP_POLICY, id="CRLF")]
FIELDS = [
    "Message-ID",
    "In-Reply-To",
    "References",
    "Resent-Message-ID",
    "Content-ID",
    "Original-Message-ID",  # (of the mail a read receipt is about, RFC 8098)
    "Thread-Index",  # (Outlook's of a conversation: it grows with every answer)
]


def identifier(length: int, seed: int = 0) -> str:
    """An id of ``length`` characters, made of what the ids of real programs are made of."""
    letters = random.Random(seed).choices("ABCDEFabcdef0123456789.-_$=+", k=length - 14)
    return f"<{''.join(letters)}@example.org>"


def composed(name: str, value: str, policy: Any = DEFAULT_POLICY) -> bytes:
    """A message the server makes: the field is set on it, and it is written."""
    message = EmailMessage(policy=policy)
    message.set_content("text")  # (first: it takes every Content-* field away)
    message[name] = value
    return message.as_bytes()


def written_again(name: str, value: str, policy: Any = DEFAULT_POLICY) -> bytes:
    """A message somebody else made, read and written whole (a phone's forward that gets the files
    of the original, a mail attached to another)."""
    raw = f"{name}: {value}\r\nSubject: s\r\n\r\ntext\r\n".encode("utf-8", "surrogateescape")
    return parse_bytes(raw, policy).as_bytes()


# --------------------------------------------------------------------------- #
# What is written
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("policy", POLICIES)
@pytest.mark.parametrize("length", [30, 65, 66, 77, 78, 82, 86, 200, 512, 513, 900, 997])
@pytest.mark.parametrize("name", FIELDS)
def test_an_identifier_is_written_as_it_is(name: str, length: int, policy: Any) -> None:
    """78 is the first length that no line of 78 has room for, 512 the last one the standard
    library's writer had, 997 the longest a line of a message can hold."""
    ident = identifier(length)
    for raw in (composed(name, ident, policy), written_again(name, ident, policy)):
        assert raw_fields(raw, name) == [ident]
        assert max(map(len, raw.splitlines())) <= (78 if length < 78 else 998)


@pytest.mark.parametrize("policy", POLICIES)
@pytest.mark.parametrize(
    "ids",
    [
        pytest.param([MICROSOFT_365_ID], id="one"),
        pytest.param([MICROSOFT_365_ID, "<b@remote.example>", AMAZON_SES_ID], id="long and short"),
        pytest.param([identifier(82, n) for n in range(6)], id="six long, within 512 characters"),
        pytest.param([identifier(82, n) for n in range(7)], id="seven long, over 512 characters"),
        pytest.param([identifier(40 + n % 60, n) for n in range(200)], id="two hundred"),
        pytest.param([OUTLOOK_ID, "<a..b,c@[192.0.2.1]>", "<no-at-sign>"], id="odd ones"),
    ],
)
def test_references_name_every_message_of_the_thread(ids: list[str], policy: Any) -> None:
    for raw in (
        composed("References", " ".join(ids), policy),
        written_again("References", " ".join(ids), policy),
        written_again("References", "\r\n\t".join(ids), policy),
    ):
        (text,) = raw_fields(raw, "References")
        assert text.split() == ids


def test_ids_that_fit_are_folded_as_the_standard_library_folds_them() -> None:
    """Nothing changes for ids that fit on a line: the bytes are those the standard library writes,
    which wraps between two ids and never inside one."""
    rng = random.Random(4)
    for number in range(400):
        ids = [identifier(rng.randint(20, 77), number + n) for n in range(rng.randint(1, 6))]
        for name in ("In-Reply-To", "References"):
            text = " ".join(ids)
            assert composed(name, text, SMTP_POLICY) == composed(name, text, stdlib_policy.SMTP)


def test_an_identifier_that_no_line_can_hold_is_left_out() -> None:
    """998 characters are the most a line may have (RFC 5322 section 2.1.1): a server that holds to
    it refuses the whole mail. The other ids of the field stay, also those that a program put
    behind each other with commas and no blank."""
    endless = identifier(1200)
    for text, wanted in (
        (endless, ""),
        (
            f"<a@remote.example> {endless} {MICROSOFT_365_ID}",
            f"<a@remote.example> {MICROSOFT_365_ID}",
        ),
        (
            ",".join([MICROSOFT_365_ID] * 6 + [AMAZON_SES_ID] * 8),
            f"{MICROSOFT_365_ID} {AMAZON_SES_ID}",
        ),
    ):
        for raw in (composed("References", text), written_again("References", text)):
            (found,) = raw_fields(raw, "References")
            assert " ".join(found.split()) == wanted
            assert max(map(len, raw.splitlines())) <= 998


def test_no_line_break_or_nul_of_an_identifier_reaches_the_field() -> None:
    word = (
        "=?utf-8?b?PGFAYj4NCkJjYzogZXZlQGV2aWwuZXhhbXBsZQ==?="  # "<a@b>\r\nBcc: eve@evil.example"
    )
    raw = composed("References", f"{word} <c\x00d@remote.example>")
    assert raw_fields(raw, "Bcc") == [] and b"\x00" not in raw
    assert "<a@b>" in raw_fields(raw, "References")[0]
    assert raw_fields(written_again("References", word), "References") == [word]
    # (a Message-ID is the one field that is written raw beyond ASCII)
    raw = composed("Message-ID", "=?utf-8?q?=3C7=00=40M=C3=9CLLER=3E?=")
    assert raw_fields(raw, "Message-ID")[0].encode("latin-1").decode() == "<7 @M\u00dcLLER>"


def test_an_identifier_beyond_ascii_does_not_hold_the_mail_back() -> None:
    """Such an id has no plain form in a message that is written in ASCII, and written raw it would
    need SMTPUTF8 of every server on the way. It is written as any text is and read back, so that
    the answer is in its conversation here. The ids beside it stay plain."""
    text = f"<a@remote.example> <7@M\u00dcLLER> {MICROSOFT_365_ID}"
    raw = composed("References", text)
    assert raw.isascii()
    assert parse_message(raw).references == text
    first, _, last = raw_fields(raw, "References")[0].split()
    assert (first, last) == ("<a@remote.example>", MICROSOFT_365_ID)
    glued = composed("References", f"<a@remote.example>,<7@M\u00dcLLER>,{MICROSOFT_365_ID}")
    assert MICROSOFT_365_ID in raw_fields(glued, "References")[0].split()
    assert message_id_tokens(parse_message(glued).references) == text.split()
    utf8 = composed("References", text, SMTP_POLICY.clone(utf8=True))
    assert raw_fields(utf8, "References")[0].encode("latin-1").decode() == text


def test_the_raw_bytes_of_a_foreign_identifier_are_kept() -> None:
    """An id with a Latin-1 letter, as its program sent it: the other side knows it by its bytes."""
    text = b"<7@M\xdcLLER> <b@remote.example>".decode("ascii", "surrogateescape")
    raw = written_again("References", text)
    assert b"References: <7@M\xdcLLER> <b@remote.example>\n" in raw


def test_the_picture_of_a_forwarded_mail_keeps_its_content_id() -> None:
    """The text shows the picture by its Content-ID (``cid:``), which some programs make long."""
    cid = identifier(120)
    message = EmailMessage(policy=DEFAULT_POLICY)
    message.set_content(f'<img src="cid:{cid[1:-1]}">', subtype="html")
    message.add_attachment(b"png", maintype="image", subtype="png", cid=cid, disposition="inline")
    raw = message.as_bytes()
    assert raw_part_fields(raw, "Content-ID") == [cid]
    (picture,) = parse_message(raw).attachments
    assert picture.is_inline and picture.content_id == cid[1:-1]


@pytest.mark.parametrize(
    ("field", "name"),
    [
        ("<=?utf-8?Q?Gesch=C3=A4ftslogo?=>", "Geschäftslogo"),
        ("<=?utf-8?B?5Zu+54mH?=>", "\u56fe\u7247"),
        (
            "<=?us-ascii?Q?company-logo-header-image-2026-newsletter-01234?=\r\n =?us-ascii?Q?5?=>",
            "company-logo-header-image-2026-newsletter-012345",
        ),
        (
            "<=?utf-8?Q?Unser_Gesch=C3=A4ftslogo_f=C3=BCr_die_gro=C3=9Fe_Wintera?=\r\n"
            " =?utf-8?Q?ktion_2026.png?=>",
            "Unser Gesch\u00e4ftslogo f\u00fcr die gro\u00dfe Winteraktion 2026.png",
        ),
        (
            "<=?utf-8?B?5YWs5Y+45qCH5b+X5YWs5Y+45qCH5b+X5YWs5Y+45qCH5b+X5YWs5Y+4?=\r\n"
            " =?utf-8?B?5qCH5b+X?=>",
            "\u516c\u53f8\u6807\u5fd7" * 4,
        ),
        (f"<=?us-ascii?Q?{'company-logo-' * 5}2026?=>", "company-logo-" * 5 + "2026"),
        ("<logo@shop.example>", "logo@shop.example"),
    ],
)
def test_a_picture_from_a_shop_is_found_by_the_name_in_the_text(field: str, name: str) -> None:
    """PHPMailer, the mail library of most shops, encodes the name inside the brackets, a long one
    in pieces of a line each."""
    raw = (
        "Subject: Your order\r\nMIME-Version: 1.0\r\n"
        'Content-Type: multipart/related; boundary="B"; type="text/html"\r\n\r\n'
        "--B\r\nContent-Type: text/html; charset=utf-8\r\nContent-Transfer-Encoding: 8bit\r\n\r\n"
        f'<p>Thank you</p><img src="cid:{name}">\r\n'
        f"--B\r\nContent-Type: image/png\r\nContent-ID: {field}\r\n"
        "Content-Disposition: inline; filename=logo.png\r\n\r\nPNG\r\n--B--\r\n"
    ).encode()
    for message in (raw, parse_bytes(raw, SMTP_POLICY).as_bytes()):
        parsed = parse_message(message)
        (picture,) = parsed.attachments
        assert picture.is_inline and picture.content_id == name
        assert f"cid:{name}" in (parsed.native_body or "")


# --------------------------------------------------------------------------- #
# What versions up to 0.1.7 wrote
# --------------------------------------------------------------------------- #

#: ``In-Reply-To`` and ``References`` as 0.1.7 wrote them, in drafts and Sent copies that are still
#: in the store and in mail that the answers of others quote.
WRITTEN_BEFORE = (
    b"In-Reply-To: =?utf-8?q?=3CDB9PR08MB6732C1D2E3F405162738495A6B7C2=40DB9PR08MB?=\r\n"
    b" =?utf-8?q?6732=2Eeurprd08=2Eprod=2Eoutlook=2Eexample=3E?=\r\n"
    b"References: <root@remote.example> =?utf-8?q?=3CDB9PR08MB6732C1D2E3F405162738?=\r\n"
    b" =?utf-8?q?495A6B7C2=40DB9PR08MB6732=2Eeurprd08=2Eprod=2Eoutlook=2Eexample?=\r\n"
    b" =?utf-8?q?=3E?= <short@remote.example>\r\n\r\ntext\r\n"
)


def test_what_an_earlier_version_wrote_is_read_as_the_ids_it_means() -> None:
    parsed = parse_message(WRITTEN_BEFORE)
    assert parsed.in_reply_to == MICROSOFT_365_ID
    assert parsed.references is not None
    assert parsed.references.split() == [
        "<root@remote.example>",
        MICROSOFT_365_ID,
        "<short@remote.example>",
    ]


def test_references_over_512_characters_of_an_earlier_version_are_read() -> None:
    """The guard's own writer made them, with base64 words (``fold_text``, for free text now)."""
    ids = [identifier(82, n) for n in range(12)]
    field = fold_text(
        "References", " ".join(ids), max_line_length=78, linesep="\r\n", utf8=False, wrap_long=True
    )
    assert "<" not in field
    raw = field.encode() + b"\r\ntext\r\n"
    assert message_id_tokens(parse_message(raw).references) == ids


@pytest.mark.parametrize("policy", POLICIES)
def test_an_attached_mail_keeps_the_ids_it_came_with(policy: Any) -> None:
    """A mail that another server sent with encoded ids, and signed, is attached to a new one (by a
    rule that forwards so). Written plain, they would not be what was signed."""
    raw = (
        b"MIME-Version: 1.0\r\nSubject: Fwd\r\n"
        b'Content-Type: multipart/mixed; boundary="B"\r\n\r\n--B\r\n'
        b"Content-Type: message/rfc822\r\n\r\n" + WRITTEN_BEFORE + b"--B--\r\n"
    )
    ends = parse_bytes(raw, policy).as_bytes().replace(b"\r\n", b"\n")
    assert WRITTEN_BEFORE.replace(b"\r\n", b"\n") in ends


def test_a_signed_part_is_written_as_it_came() -> None:
    """The signature is over the bytes of the part (RFC 1847 section 2.1), encoded id and all."""
    part = (
        b"Content-Type: image/png\r\nContent-ID: =?utf-8?q?=3Ca=40remote=2Eexample=3E?=\r\n"
        b"Content-Transfer-Encoding: base64\r\n\r\nAAAA\r\n"
    )
    raw = (
        b'Content-Type: multipart/signed; protocol="application/pkcs7-signature"; boundary="S"\r\n'
        b"In-Reply-To: " + MICROSOFT_365_ID.encode() + b"\r\n\r\n--S\r\n" + part + b"--S\r\n"
        b"Content-Type: application/pkcs7-signature\r\n\r\nAAAA\r\n--S--\r\n"
    )
    out = parse_bytes(raw, SMTP_POLICY).as_bytes()
    assert part in out
    assert raw_fields(out, "In-Reply-To") == [MICROSOFT_365_ID]


# --------------------------------------------------------------------------- #
# The one reading of a Message-ID
# --------------------------------------------------------------------------- #

O1 = "<o1@remote.example>"
MESSAGE_IDS = {
    "plain": (O1, O1),
    "Microsoft 365": (MICROSOFT_365_ID, MICROSOFT_365_ID),
    "desktop Outlook, two at signs": (OUTLOOK_ID, OUTLOOK_ID),
    "a blank behind": (f"{O1} ", O1),
    "blanks and a tab behind": (f"{O1} \t ", O1),
    "a comment behind": (f"{O1} (added by postmaster@remote.example)", O1),
    "a comment without a blank": (f"{O1}(added)", O1),
    "text behind": (f"{O1} junk", O1),
    "a second id": (f"{O1} <o2@remote.example>", O1),
    "on a line of its own": (f"\r\n {O1}", O1),
    "a line of its own and a comment on the next": (f"\r\n {O1}\r\n\t(added)", O1),
    "no at sign": ("<o1.remote.example>", "<o1.remote.example>"),
    "characters no atom has": ("<a..b,c;d@remote.example>", "<a..b,c;d@remote.example>"),
    "a quoted part": ('<"a(b"@remote.example>', '<"a(b"@remote.example>'),
    "no angle brackets": ("o1@remote.example ", "o1@remote.example"),
    "a blank inside": ("<17663 shop@www.shop.example>", "<17663 shop@www.shop.example>"),
    "an angle bracket that never closes, and no machine": ("<o1", "<o1"),
    "angle brackets alone": ("<<<", "<<<"),
    "encoded by an old program": ("=?utf-8?q?=3Co1=40remote=2Eexample=3E?=", O1),
    "the look of an encoded word inside": ("<o=?utf-8?q?1?=@x.example>",) * 2,
    "one that is a line break": (
        "<o=?utf-8?q?=0D=0A?=@x.example>",
        "<o=?utf-8?b?IA==?=@x.example>",
    ),
    "nothing": ("", None),
    "a word with nothing in it": ("=?utf-8?q??=", None),
}


@pytest.mark.parametrize("case", list(MESSAGE_IDS))
def test_a_message_is_stored_and_looked_up_under_the_id_it_was_sent_with(case: str) -> None:
    field, wanted = MESSAGE_IDS[case]
    raw = f"From: carol@remote.example\r\nMessage-ID: {field}\r\n\r\ntext\r\n".encode()
    assert parse_message(raw).internet_message_id == wanted  # (what the store is given)
    assert message_id_of(raw) == wanted  # (what a second copy of it is looked up by)


@pytest.mark.parametrize(
    "field",
    [
        "<o1@remote.example",
        "<o1@remote.example >",
        "\r\n <o1@remote.example",
        "<o1@remote.example (added by postmaster@remote.example)",
    ],
)
def test_an_id_that_has_lost_its_end_gets_one(field: str) -> None:
    """Without it no answer could name the message, and each began a conversation of its own."""
    raw = f"From: carol@remote.example\r\nMessage-ID: {field}\r\n\r\ntext\r\n".encode()
    assert parse_message(raw).internet_message_id == O1
    assert message_id_of(raw) == O1


@pytest.mark.parametrize("case", list(MESSAGE_IDS))
def test_an_answer_names_the_message_by_the_id_it_is_stored_under(case: str) -> None:
    """Whatever ``<...>`` a Message-ID is stored as is what In-Reply-To and References are read as,
    when they quote the field as it came."""
    field, wanted = MESSAGE_IDS[case]
    if wanted is None or message_id_tokens(wanted) != [wanted]:
        return  # (not an identifier: nothing to look a message up by)
    raw = f"In-Reply-To: {field}\r\nReferences: {field}\r\n\r\ntext\r\n".encode()
    parsed = parse_message(raw)
    assert message_id_tokens(parsed.in_reply_to)[0] == wanted
    assert message_id_tokens(parsed.references)[0] == wanted


def test_the_fields_and_the_id_of_no_text() -> None:
    from pyexchangeserver.content.conversation import message_id
    from pyexchangeserver.content.headerguard import IDENTIFIER_FIELDS

    assert {name.lower() for name in FIELDS} == IDENTIFIER_FIELDS
    assert message_id(None) is None and message_id("  \r\n ") is None


def test_a_draft_that_is_composed_again_keeps_its_own_id() -> None:
    """The Message-ID of a client's draft is carried over when its text is changed: the whole of
    it, so that the message is stored under the id it has."""
    raw = composed("Message-ID", OUTLOOK_ID)
    assert raw_fields(raw, "Message-ID") == [OUTLOOK_ID]
    assert str(parse_bytes(raw)["message-id"]) == OUTLOOK_ID
