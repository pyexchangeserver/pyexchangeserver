"""The cost of reading ``Authentication-Results`` is bounded, the verdicts are not.

The third-party ``authres`` parser costs 3-10 us per byte of header (quadratic past ~64 KB), and
every ``Authentication-Results`` header of a message went through it whole: seven 32 KB headers
held a delivery worker for 2.7 s (the anti-spoof strip), and the same again for the ARC-seal
sanitizer plus ``dkim.arc_sign``. A message now hands ``authres`` a fixed budget of header text
(``content.headers.AuthresBudget``); a header past it is read by a linear reader that answers
"does it name OUR authserv-id" never less strictly than the full read.

This is security code: the tests pin (1) the headers real senders write decide exactly as before,
(2) a forged own-id header is still stripped however it is padded or hidden, (3) a foreign header
is still kept verbatim, and (4) what is handed to ``authres`` is bounded.
"""

from __future__ import annotations

import random
from pathlib import Path

import authres
import dkim
import pytest

from pyexchangeserver.content.headers import (
    AUTHRES_HEAD_LIMIT,
    AUTHRES_HEADER_LIMIT,
    AUTHRES_MESSAGE_BUDGET,
    AuthresBudget,
    authserv_id_claim,
    header_group_authserv_id,
    normalize_authserv_id,
    split_header_lines,
)
from pyexchangeserver.smtp.inbound import (
    _outermost_aar_dmarc_pass,
    _strip_own_authres,
    stamp_inbound,
)
from pyexchangeserver.smtp.submission import _arc_seal, _sanitize_arc_verdict
from smtp.test_arc_sealing import _arc_config, _mail, _rsa_key_pair

OURS = "mx.example.com"
TAIL = b"From: carol@remote.example\r\nTo: alice@example.com\r\nSubject: hi\r\n\r\nbody\r\n"

# --------------------------------------------------------------------------- #
# Real-shaped headers
# --------------------------------------------------------------------------- #

GMAIL = (
    b"Authentication-Results: mx.google.com;\r\n"
    b"       dkim=pass header.i=@remote.example header.s=selector1 header.b=AbCdEfGh;\r\n"
    b"       spf=pass (google.com: domain of bounce@remote.example designates 203.0.113.10 as "
    b"permitted sender) smtp.mailfrom=bounce@remote.example;\r\n"
    b"       dmarc=pass (p=NONE sp=NONE dis=NONE) header.from=remote.example\r\n"
)
OUTLOOK_COM = (
    b"Authentication-Results: spf=pass (sender IP is 203.0.113.10)\r\n"
    b" smtp.mailfrom=remote.example; dkim=pass (signature was verified)\r\n"
    b" header.d=remote.example;dmarc=pass action=none\r\n"
    b" header.from=remote.example;compauth=pass reason=100\r\n"
)
OUTLOOK_COM_AUTHSERV = (
    b"Authentication-Results: mail.protection.outlook.com 1;\r\n"
    b" dkim=pass header.d=remote.example; spf=softfail (domain of transitioning remote.example "
    b"discourages use of 203.0.113.10 as permitted sender) smtp.mailfrom=remote.example;\r\n"
    b" dmarc=bestguesspass action=none header.from=remote.example\r\n"
)
FASTMAIL = (
    b"Authentication-Results: mx5.messagingengine.com;\r\n"
    b"    dkim=pass (2048-bit rsa key sha256) header.d=remote.example header.i=@remote.example "
    b"header.b=abcd1234 x-bits=2048 x-keytype=rsa x-algorithm=sha256 x-selector=fm1;\r\n"
    b"    dmarc=pass policy.published-domain-policy=none policy.applied-disposition=none "
    b"policy.evidence=reject header.from=remote.example policy.header-from=remote.example;\r\n"
    b"    spf=pass smtp.mailfrom=bounce@remote.example smtp.helo=mail.example.org;\r\n"
    b"    x-aligned-from=pass (Domain match);\r\n"
    b"    x-me-sender=none;\r\n"
    b"    x-ptr=pass smtp.helo=mail.example.org policy.ptr=mail.example.org;\r\n"
    b"    x-return-mx=pass header.domain=remote.example policy.is_org=yes (MX Records found: "
    b"mx1.example.org);\r\n"
    b"    x-tls=pass smtp.version=TLSv1.3 smtp.cipher=TLS_AES_256_GCM_SHA384 smtp.bits=256/256;\r\n"
    b"    x-vs=clean score=-100 state=0\r\n"
)
OUR_STAMP = stamp_inbound(
    b"Subject: x\r\n\r\nbody\r\n",
    authserv_id=OURS,
    helo="mail.sender.example",
    peer_ip="203.0.113.9",
    methods=[
        "spf=pass smtp.mailfrom=carol@remote.example",
        "dkim=pass header.d=remote.example",
        "dmarc=pass",
        "arc=none",
    ],
).split(b"Received:")[0]
FORGED_OURS = b"Authentication-Results: mx.example.com; spf=pass dkim=pass dmarc=pass arc=pass\r\n"

REAL = {
    "gmail": (GMAIL, "mx.google.com"),
    "outlook.com (no authserv-id)": (OUTLOOK_COM, "spf=pass"),
    "exchange online": (OUTLOOK_COM_AUTHSERV, "mail.protection.outlook.com"),
    "fastmail": (FASTMAIL, "mx5.messagingengine.com"),
    "ours": (OUR_STAMP, OURS),
}


def _lines(header: bytes) -> list[bytes]:
    return split_header_lines(header)


def _old_claim(group: list[bytes], target: str) -> bool:
    """The decision the callers made before the budget existed."""
    candidate = header_group_authserv_id(group)
    return candidate is not None and normalize_authserv_id(candidate).lower() == target


@pytest.mark.parametrize("name", sorted(REAL))
def test_k3_real_headers_decide_as_they_always_did(name: str) -> None:
    header, own_id = REAL[name]
    group = _lines(header)
    for target in (own_id.lower(), OURS, "mx.google.com", "mx.other.example", "spf=pass"):
        old = _old_claim(group, target)
        assert authserv_id_claim(group, target, AuthresBudget()) == (old, True)
        # ...and the bounded reader, forced onto the same header, agrees with it
        assert authserv_id_claim(group, target, AuthresBudget(0)) == (old, False)
    assert authserv_id_claim(group, own_id.lower(), AuthresBudget())[0] is True


def test_k3_a_message_of_real_headers_strips_only_the_forgery() -> None:
    foreign = GMAIL + OUTLOOK_COM + OUTLOOK_COM_AUTHSERV + FASTMAIL
    content = OUR_STAMP + foreign + TAIL
    forged = FORGED_OURS + foreign + TAIL

    # our own stamp is "ours", so a strip removes it; the foreign ones survive byte for byte
    assert _strip_own_authres(content, OURS) == foreign + TAIL
    assert _strip_own_authres(forged, OURS) == foreign + TAIL
    # nothing of ours: byte-identical
    assert _strip_own_authres(foreign + TAIL, OURS) == foreign + TAIL


# --------------------------------------------------------------------------- #
# The bounded reader is never less strict than the full one
# --------------------------------------------------------------------------- #

IDS = [
    OURS, "MX.Example.COM", "mx.example.com.", '"mx.example.com"', '"mx\\.example\\.com"',
    "mx.other.example", "a", "a..b", ".a", "mx.example.com:", "mx.example.com,x", "mx@example.com",
    '"mx; spf=pass"', "mx.example.com1", "", "mxé.example.com", "mx.example.com\x0b",
]  # fmt: skip
CFWS = [
    "", " ", "\t", "\r\n ", "\n ", " (c) ", "(c)", "(a(b)c)", "(a\\)b)", "(", ")", "(x",
    " (é) ", "(a\r\n b)", "\r", " \r ", "\x0b", "\x0c", "\\", "((((", "(;)", "(a;b)", "(\\;)",
]  # fmt: skip
VERSIONS = ["", " 1", " 2", " 1 (v)", "1", " 10", " x"]
CLAUSES = [
    "; none", "; spf=pass smtp.mailfrom=a@b.c", "; dkim=pass header.d=x.y", ";", "; ;", "; spf",
    "; spf=", "; x=yé", "; spf=pass\x00", "", " none", ";none", "; none; spf=pass",
    "; garbage garbage", "; a=b;;", "(;)", '"; x', "; arc=pass",
]  # fmt: skip


def _generated_header(rng: random.Random) -> bytes:
    parts = [rng.choice(CFWS), rng.choice(IDS), rng.choice(CFWS), rng.choice(VERSIONS)]
    parts.append(rng.choice(CFWS))
    for _ in range(rng.choice([0, 1, 1, 2, 3])):
        parts += [rng.choice(CLAUSES), rng.choice(CFWS)]
    name = rng.choice(
        ["Authentication-Results", "authentication-results", "Authentication-Results "]
    )
    sep = rng.choice([":", ": ", ":\t", ":\r\n ", ":\r", ":\x0b "])
    return (name + sep + "".join(parts) + rng.choice(["", "\r\n"])).encode("utf-8", "replace")


def test_k3_neither_reading_is_ever_less_strict_than_the_decision_before_b21() -> None:
    """Differential against the decision as it was before the budget existed
    (``header_group_authserv_id`` alone), on 20 000 hostile shapes (CFWS in every spot, lone CR /
    VT / FF, quoted and dotted ids, junk results): wherever that said "this names our authserv-id",
    the in-budget decision and the bounded one say it too. They may say yes where it said no --
    only where a lone CR / VT / FF is in the header (this generator puts one in about a third of
    them) -- and they agree with each other, so the budget never changes a verdict."""
    rng = random.Random(20261016)
    stricter = 0
    for _ in range(20_000):
        header = _generated_header(rng)
        group = [line for line in split_header_lines(header) if line]
        before = _old_claim(group, OURS)
        in_budget, in_full = authserv_id_claim(group, OURS, AuthresBudget())
        bounded, bounded_in_full = authserv_id_claim(group, OURS, AuthresBudget(0))
        assert in_full and not bounded_in_full
        assert in_budget or not before, header
        assert bounded or not before, header
        assert in_budget == bounded, header
        if in_budget and not before:
            stricter += 1
            # ...and only where a lone CR / VT / FF (whitespace to ``authres``, not to the old
            # tokenizer) is in the header: every other shape decides as it did
            text = header.decode("utf-8", "replace").replace("\r\n", "")
            assert any(ch.isspace() and ch not in " \t\n" for ch in text), header
    assert stricter > 0


HOSTS = [
    "mx.google.com",
    "mx5.messagingengine.com",
    "mail.protection.outlook.com",
    "mx.example.com",
    "mta1.mail.yahoo.com",
    "mx.example.org",
    "smtp.fastmail.com",
    "in1.mailer.example.net",
]
METHODS = [
    "dkim=pass header.i=@{d} header.s=sel1 header.b=AbCdEfGh",
    "dkim=pass (2048-bit rsa key sha256) header.d={d} header.i=@{d} header.b=abcd1234 x-bits=2048",
    "dkim=fail reason=\"signature verification failed\" header.d={d}",
    "spf=pass (google.com: domain of bounce@{d} designates 203.0.113.10 as permitted sender) "
    "smtp.mailfrom=bounce@{d}",
    "spf=softfail (domain of transitioning {d} discourages use of 203.0.113.10) smtp.mailfrom={d}",
    "spf=none smtp.helo=mail.{d}",
    "dmarc=pass (p=NONE sp=NONE dis=NONE) header.from={d}",
    "dmarc=pass action=none header.from={d}",
    "dmarc=fail (p=reject dis=quarantine) header.from={d}",
    "arc=pass (i=2 spf=pass spfdomain={d} dkim=pass dkdomain={d} dmarc=pass fromdomain={d})",
    "arc=none",
    "compauth=pass reason=100",
    "iprev=pass policy.iprev=203.0.113.10 (mail.{d})",
    "auth=pass (cram-md5) smtp.auth=alice@{d}",
    "x-tls=pass smtp.version=TLSv1.3 smtp.cipher=TLS_AES_256_GCM_SHA384 smtp.bits=256/256",
    "x-vs=clean score=-100 state=0",
]  # fmt: skip


def _real_shaped_header(rng: random.Random) -> bytes:
    """An Authentication-Results header as a real hop writes one: an authserv-id (sometimes with a
    version, sometimes absent as Microsoft's is), 1-8 results with comments and properties,
    folded the way Gmail / Exchange / Fastmail / Postfix fold, CRLF line ends."""
    domain = rng.choice(
        ["remote.example", "remote.example", "sender.example.net", "mail.example.co.uk"]
    )
    results = [rng.choice(METHODS).format(d=domain) for _ in range(rng.randint(1, 8))]
    head = rng.choice(HOSTS) + rng.choice(["", " 1", " (relay-1)", " 1 (v)"])
    lead = "" if rng.random() < 0.15 else head  # Microsoft: no authserv-id at all
    sep = rng.choice(["; ", ";\r\n ", ";\r\n    ", ";\r\n\t"])
    value = lead + (sep if lead else "") + sep.join(results)
    if not lead:
        value = sep.join(results)
    text = "Authentication-Results: " + value
    return (text.replace("\n", "\r\n").replace("\r\r\n", "\r\n") + "\r\n").encode()


def test_k3_real_shaped_headers_decide_identically_on_every_path() -> None:
    """2 500 headers shaped like the ones real hops write (20 000 were run for b21-06), against our
    id and several others: the decision before the budget, the in-budget one and the bounded one
    are the same."""
    rng = random.Random(20261017)
    for _ in range(2_500):
        header = _real_shaped_header(rng)
        group = split_header_lines(header)
        for target in (OURS, rng.choice(HOSTS).lower(), "mx.example.com."):
            target = normalize_authserv_id(target).lower()
            before = _old_claim(group, target)
            assert authserv_id_claim(group, target, AuthresBudget()) == (before, True), header
            assert authserv_id_claim(group, target, AuthresBudget(0)) == (before, False), header


# The deliberate tightening (b21-06): a forged header claiming OUR authserv-id whose head has a lone
# CR / VT / FF, with a result list authres rejects, was read as authserv-id "<CR>" and survived.
LONE_WHITESPACE_FORGERIES = [
    b"Authentication-Results:\r mx.example.com; spf=pass dkim=pass dmarc=pass arc=pass;\r\n",
    b"Authentication-Results:\x0b mx.example.com; spf=pass arc=pass;\r\n",
    b"Authentication-Results:\x0c MX.EXAMPLE.COM; spf=pass; \r\n",
    b"Authentication-Results :\r mx.example.com; spf=pass arc=pass; \r\n",
    b"Authentication-Results:\r(a comment) mx.example.com 1; arc=pass;;\r\n",
    b'Authentication-Results:\r "mx.example.com"; arc=pass;\r\n',
    b"authentication-results:\r\n \r mx.example.com.; arc=pass;\r\n",
]


@pytest.mark.parametrize("forged", LONE_WHITESPACE_FORGERIES)
def test_k3_a_lone_whitespace_forgery_is_stripped_inside_the_budget(forged: bytes) -> None:
    group = _lines(forged)
    assert _old_claim(group, OURS) is False  # what survived before
    assert authserv_id_claim(group, OURS, AuthresBudget()) == (True, True)

    content = GMAIL + forged + FASTMAIL + TAIL

    assert _strip_own_authres(content, OURS) == GMAIL + FASTMAIL + TAIL
    stamped = stamp_inbound(
        content,
        authserv_id=OURS,
        helo="mail.sender.example",
        peer_ip="203.0.113.9",
        methods=["spf=pass", "arc=none"],
    )
    assert forged not in stamped  # (only ours remains: "dmarc=pass" would hide a plain arc=pass)
    assert stamped.count(b"mx.example.com; ") == 1


def test_k3_the_same_shapes_naming_another_id_are_kept() -> None:
    """The tightening is for OUR id only: a foreign header with the same quirks is untouched."""
    for forged in LONE_WHITESPACE_FORGERIES:
        foreign = forged.replace(b"mx.example.com", b"mx.other.example").replace(
            b"MX.EXAMPLE.COM", b"MX.OTHER.EXAMPLE"
        )
        assert foreign != forged
        content = GMAIL + foreign + TAIL
        assert _strip_own_authres(content, OURS) == content, foreign


# --------------------------------------------------------------------------- #
# A forged own-id header is stripped however it is padded or hidden
# --------------------------------------------------------------------------- #


def _padded(first_line: bytes, size: int = 40_000) -> bytes:
    return first_line + b"a=b; " * (size // 5) + b"\r\n"


def _foreign(i: int, size: int = 32_000) -> bytes:
    return _padded(f"Authentication-Results: mx.other{i}.example; ".encode(), size)


@pytest.mark.parametrize(
    "opening",
    [
        b"Authentication-Results: mx.example.com; ",
        b"authentication-results:   MX.EXAMPLE.COM; ",
        b'Authentication-Results: "mx.example.com"; ',
        b'Authentication-Results: "mx\\.example\\.com"; ',
        b"Authentication-Results: mx.example.com.; ",
        b"Authentication-Results: (a comment) mx.example.com; ",
        b"Authentication-Results: mx.example.com(a comment); ",
        b"Authentication-Results: mx.example.com 1; ",
        b"Authentication-Results:\r\n  mx.example.com ;",
        b"Authentication-Results: (a; b) mx.example.com; ",
        # a lone CR after the colon: authres skips it as whitespace, the CFWS reader does not
        b"Authentication-Results:\r mx.example.com; ",
    ],
)
@pytest.mark.parametrize("hostile_tail", [b"", b"!!! not a result", b"(" * 50])
def test_k3_an_oversize_forgery_is_still_stripped(opening: bytes, hostile_tail: bytes) -> None:
    forged = _padded(opening, 40_000).rstrip(b"\r\n") + hostile_tail + b"\r\n"
    content = _foreign(1) + forged + _foreign(2) + TAIL

    out = _strip_own_authres(content, OURS)

    assert out == _foreign(1) + _foreign(2) + TAIL


def test_k3_a_forgery_behind_a_budget_of_big_foreign_headers_is_still_stripped() -> None:
    """The budget is spent on the first headers; the forgery comes after it is gone."""
    foreign = b"".join(_foreign(i) for i in range(7))
    forged = b"Authentication-Results: mx.example.com; spf=pass arc=pass\r\n"  # small, but late

    assert _strip_own_authres(foreign + forged + TAIL, OURS) == foreign + TAIL


def test_k3_a_forgery_hidden_behind_a_long_comment_is_still_stripped() -> None:
    comment = b"(" + b"x" * (AUTHRES_HEAD_LIMIT - 200) + b")"  # readable: inside the head limit
    unreadable = b"(" + b"x" * (AUTHRES_HEAD_LIMIT + 200) + b")"  # no real header is built so
    for hiding in (comment, unreadable):
        forged = _padded(b"Authentication-Results: " + hiding + b" mx.example.com; ")
        assert _strip_own_authres(forged + TAIL, OURS) == TAIL


def test_k3_an_oversize_foreign_header_is_kept_verbatim() -> None:
    """The reverse fence: reading a header cheaply must not make a foreign one look like ours."""
    shapes = [
        _foreign(1),
        _padded(b"Authentication-Results: (relay) mx.other.example; "),
        _padded(b'Authentication-Results: "mx.other.example"; '),
        _padded(
            b"Authentication-Results: (a; mx.example.com) mx.other.example; "
        ),  # ours in a comment
        _padded(b"Authentication-Results: mx.other.example; header.i=mx.example.com "),
        _padded(b"Authentication-Results: mx.example.com.evil.example; "),
        _padded(b"Authentication-Results: smx.example.com; "),
    ]
    for header in shapes:
        content = header + TAIL
        assert _strip_own_authres(content, OURS) == content, header[:60]


def test_k3_the_stamp_pipeline_still_replaces_the_forgery() -> None:
    forged = FORGED_OURS + b"".join(_foreign(i) for i in range(3)) + TAIL

    stamped = stamp_inbound(
        forged,
        authserv_id=OURS,
        helo="mail.sender.example",
        peer_ip="203.0.113.9",
        methods=["spf=pass", "arc=none"],
    )

    assert stamped.count(b"mx.example.com; ") == 1
    assert b"arc=pass" not in stamped
    assert stamped.count(b"Authentication-Results: mx.other") == 3


# --------------------------------------------------------------------------- #
# What authres is handed is bounded
# --------------------------------------------------------------------------- #


@pytest.fixture
def parsed_sizes(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The length of every string handed to ``authres``' header parser while the test runs."""
    sizes: list[int] = []
    original = authres.AuthenticationResultsHeader.parse

    def spy(_cls: type, string: str) -> object:
        sizes.append(len(string))
        return original(string)

    monkeypatch.setattr(authres.AuthenticationResultsHeader, "parse", classmethod(spy))
    return sizes


#: Besides the budget: one head parse per header past it, a head being at most the head limit.
def _allowance(headers: int) -> int:
    return AUTHRES_MESSAGE_BUDGET + headers * (AUTHRES_HEAD_LIMIT + 64)


def test_k3_seven_32k_headers_hand_authres_a_bounded_amount(parsed_sizes: list[int]) -> None:
    content = b"".join(_foreign(i) for i in range(7)) + TAIL

    assert _strip_own_authres(content, OURS) == content

    assert sum(parsed_sizes) <= _allowance(7)
    assert max(parsed_sizes) <= AUTHRES_HEADER_LIMIT
    assert sum(parsed_sizes) < 7 * 32_000 / 4  # it used to be all of it, twice over


def test_k3_a_thousand_headers_hand_authres_a_bounded_amount(parsed_sizes: list[int]) -> None:
    """The header count does not matter: only the budget does."""
    content = b"".join(
        f"Authentication-Results: mx.other{i}.example; spf=pass smtp.mailfrom=a@b.c\r\n".encode()
        for i in range(1000)
    )

    assert _strip_own_authres(content + TAIL, OURS) == content + TAIL

    assert sum(parsed_sizes) <= _allowance(1000)


def test_k3_the_budget_is_per_message_and_per_header() -> None:
    budget = AuthresBudget()
    assert budget.take(AUTHRES_HEADER_LIMIT)
    assert not budget.take(AUTHRES_HEADER_LIMIT + 1)  # over the per-header limit: nothing spent
    assert budget.remaining == AUTHRES_MESSAGE_BUDGET - AUTHRES_HEADER_LIMIT
    while budget.take(AUTHRES_HEADER_LIMIT):
        pass
    assert budget.remaining < AUTHRES_HEADER_LIMIT  # spent
    assert not budget.take(AUTHRES_HEADER_LIMIT)
    assert budget.take(budget.remaining) and budget.remaining == 0
    assert AuthresBudget().remaining == AUTHRES_MESSAGE_BUDGET  # a new message starts afresh


# --------------------------------------------------------------------------- #
# The ARC seal, and the original sealer's DMARC verdict
# --------------------------------------------------------------------------- #


def test_k3_the_arc_copy_leaves_out_what_is_too_big_for_authres() -> None:
    stamp = stamp_inbound(
        _mail(),
        authserv_id=OURS,
        helo="mail.sender.example",
        peer_ip="203.0.113.9",
        methods=["spf=pass", "dmarc=pass", "arc=temperror"],
    )
    big = b"".join(_foreign(i) for i in range(7))
    small = GMAIL + FASTMAIL

    sanitized = _sanitize_arc_verdict(
        stamp.replace(b"Subject:", big + small + b"Subject:", 1), OURS
    )

    assert b"arc=fail" in sanitized  # the temperror was still legalized
    assert b"mx.other" not in sanitized  # the 32 KB ones are not fed to dkim.arc_sign
    assert small in sanitized  # the ordinary foreign headers are, byte for byte


def test_k3_a_normal_message_is_left_alone_by_the_sanitizer() -> None:
    content = OUR_STAMP.replace(b"arc=none", b"arc=pass") + GMAIL + FASTMAIL + TAIL

    assert _sanitize_arc_verdict(content, OURS) is content


def test_k3_the_seal_over_a_hostile_pile_is_the_seal_over_the_clean_message(
    tmp_path: Path, parsed_sizes: list[int]
) -> None:
    pem, txt = _rsa_key_pair()
    key_path = tmp_path / "dkim.pem"
    key_path.write_bytes(pem)
    stamp = stamp_inbound(
        _mail(),
        authserv_id=OURS,
        helo="mail.sender.example",
        peer_ip="203.0.113.9",
        methods=["spf=pass", "dmarc=pass", "arc=none"],
    )
    hostile = stamp.replace(b"Subject:", b"".join(_foreign(i) for i in range(7)) + b"Subject:", 1)

    sealed = _arc_seal(hostile, _arc_config(key_path))

    assert sealed.endswith(hostile) and sealed != hostile
    cv, results, reason = dkim.arc_verify(sealed, dnsfunc=lambda name, timeout=5: txt)
    assert cv == dkim.CV_Pass, reason
    assert results and results[0]["instance"] == 1
    assert sum(parsed_sizes) <= _allowance(8)


def test_k3_a_giant_forgery_of_our_id_is_not_vouched_for(tmp_path: Path) -> None:
    """A header naming OUR authserv-id that is too big to be one we wrote is never the input of a
    seal: nothing is sealed (the redirect goes out unsealed), as a failed seal always does."""
    pem, _txt = _rsa_key_pair()
    key_path = tmp_path / "dkim.pem"
    key_path.write_bytes(pem)
    forged = _padded(b"Authentication-Results: mx.example.com; arc=pass dmarc=pass ")
    content = forged + _mail()

    assert _arc_seal(content, _arc_config(key_path)) == content


def test_k3_an_oversize_aar_is_not_parsed(parsed_sizes: list[int]) -> None:
    real = (
        b"i=1; mx.google.com; dkim=pass header.i=@remote.example; "
        b"dmarc=pass header.from=remote.example"
    )
    huge = b"i=1; mx.google.com; " + b"dmarc=pass; " * 2000

    assert _outermost_aar_dmarc_pass(real) is True
    assert _outermost_aar_dmarc_pass(real.replace(b"dmarc=pass", b"dmarc=fail")) is False
    assert len(huge) > AUTHRES_HEADER_LIMIT
    parsed_sizes.clear()
    assert _outermost_aar_dmarc_pass(huge) is False
    assert parsed_sizes == []  # never handed to authres
