"""DMARC judges every domain a reader names of the From a client shows.

**The fault.** DMARC read the From with the strict address reader (``email.utils.getaddresses``),
and the server SHOWS the From read another way: the modern header parser of ``policy.default``
(``ParsedMessage.sender``, the item's ORIG recipient row, which EWS, EAS and the web all serve).
Where the two disagree DMARC judged another domain, or none: a From the strict reader extracts no
address from was "a message with no From" (``dmarc=none``, the Inbox), and the server showed the
victim's address all the same. Each of these is a spoof of a ``p=reject`` domain with SPF failing,
and each went to the Inbox on b3606aa::

    ceo@victim.example>            ceo@victim.example (comment        Boss <ceo@victim.example> junk
    ceo@victim.example;            =?utf-8?q?ceo=40victim.example?=   ceo@victim.example NUL
    ceo@victim.example <attacker@evil.example>                        ceo@victim.example junk

and one that goes the other way, found while pinning these: a quoted display name that holds the two
bytes of a Shift-JIS or GBK character whose second byte is a backslash (``0x95 0x5c``). The strict
reader sees an escaped quote and reads ``attacker@evil.example``, an address that passes DMARC for
its own domain; the server decodes the header block with the message's charset (or GB18030) before
it reads it, and shows ``ceo@victim.example``.

**The rule** (RFC 7489 section 6.6.1: a multi-valued From is judged for each of its domains, the
strictest policy deciding). The one From field is read the ways a client may be shown it -- the
strict reader, the modern header parser, and the display path (the sender the server stores and
shows) -- and DMARC judges the UNION of the domains they name:

* one domain: judged as a single From always was. A spoof of a ``p=reject`` domain is
  ``dmarc=fail`` in Junk, and mail that authenticates passes however the field is spelled: sloppy
  legitimate mail whose shown domain authenticates reaches the Inbox;
* several: judged as a multi-valued From (``dmarc=fail`` whatever aligns, the strictest policy
  decides), the display path's domain first, which the stamp reports;
* none: ``dmarc=none``, the Inbox, as for a message with no From. That is safe because the clients
  show the display path's reading, and a reading that names no domain shows no domain to spoof.

What no reading settles is ``dmarc=permerror`` and Junk, with the reason in the stamp
(``reason="..."``, never the value):

* more than one From field (RFC 5322 section 3.6 allows one);
* more than ``MAX_FROM_DOMAINS`` domains (the sixth was never judged);
* no From domain (no From field, or a From that no reader names a domain of) beside a Sender,
  Resent-From or Resent-Sender (EWS and EAS show one of those as the sender, an identity nothing
  authenticated); a message with no originator field at all names nobody and stays
  ``dmarc=none``;
* a domain that is not a valid domain name (a NUL, an empty label, a label of more than 63 octets,
  a name of more than 253, a domain literal, an encoded word). A raw UTF-8 (EAI) domain is
  converted to its A-label (IDNA 2008, the standard library's codec if the package is not there)
  and judged as that; only one that cannot be converted is the fault.

What is left as it was: an error of reading the From (``RecursionError`` on a few hundred nested
comments: the ``dmarc=temperror`` in Junk), and the ARC override, which neither a
structural fault nor a union of several domains gets (a trusted sealer's pass is a verdict on the
one domain it read).

Stub resolvers only (SPF, DKIM, DMARC and ARC are always injected, or replaced at module level for
port 25), so nothing here leaves the machine. The tests that pass on b3606aa too are fences: what
must not change.
"""

from __future__ import annotations

import ast
import asyncio
import base64
import json
import logging
import random
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import authres
import pytest
from aiohttp.test_utils import TestClient, TestServer
from aiosmtpd.smtp import Envelope
from aiosmtpd.smtp import Session as SmtpSession
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.config import Config
from pyexchangeserver.content.mime import parse_message
from pyexchangeserver.content.reading import MessageReading
from pyexchangeserver.smtp import inbound as inbound_module
from pyexchangeserver.smtp.inbound import (
    InboundHandler,
    SplitMessage,
    _from_domains,
    authenticate_inbound,
    evaluate_dmarc,
)
from pyexchangeserver.store import (
    Folder,
    Item,
    Mailbox,
    Recipient,
    RecipientType,
    SpecialFolder,
    create_user,
    session_scope,
)

INBOX = SpecialFolder.INBOX
JUNK = SpecialFolder.JUNK

OWN = "mx.example.com"
PEER = "203.0.113.9"
VICTIM = "victim.example"
#: ``victím.example`` and its A-label: a second domain that publishes ``p=reject``.
IDN = "victím.example"
IDN_ALABEL = "xn--victm-2sa.example"
FORMS = ("bytes", "split")
TAIL = b"To: bob@example.com\r\nSubject: s\r\n\r\nbody\r\n"

#: The words of the stamp (the code's choosing: never the From value).
SEVERAL = "more than one From field"
ELSEWHERE = "no From domain, but a Sender or Resent-From"
BAD_DOMAIN = "From domain is not a valid domain name"
TOO_MANY = "From names too many domains"

#: The dmarc clause of a spoof of the victim that DMARC judges, of the victim's own mail that
#: authenticates, and of mail of the attacker's own domain (which publishes nothing).
FAIL_VICTIM = "dmarc=fail header.from=victim.example (p=reject)"
PASS_VICTIM = "dmarc=pass header.from=victim.example (p=reject)"
NONE_EVIL = "dmarc=none header.from=evil.example"


@dataclass(frozen=True)
class Peer:
    """Who is on the other end of the SMTP session, and what SPF says of its envelope sender."""

    mail_from: str
    spf: str


#: A forgery: SPF fails for the envelope sender, and ``victim.example`` publishes ``p=reject``.
SPOOF = Peer("bob@attacker.example", "fail")
#: The real thing: the domain's own server, SPF passes and aligns with ``victim.example``.
REAL = Peer("alice@victim.example", "pass")
#: The same for the domain with a non-ASCII name, which is looked up as its A-label.
REAL_IDN = Peer(f"alice@{IDN_ALABEL}", "pass")


def _dmarc_of_the_world(name: str) -> str | None:
    """``victim.example`` and ``victím.example`` (as its A-label) publish ``p=reject``; nobody else
    publishes anything."""
    if name in (f"_dmarc.{VICTIM}", f"_dmarc.{IDN_ALABEL}"):
        return "v=DMARC1; p=reject"
    return None


def _field(value: bytes) -> bytes:
    return b"From: " + value + b"\r\n"


# --------------------------------------------------------------------------- #
# The shapes
# --------------------------------------------------------------------------- #

#: The header lines (before ``TAIL``) of a From the readers do not read alike, and between which
#: the victim's domain is the only one named. Each went to the Inbox as "no From" (``dmarc=none``)
#: where the strict reader found no address in it, and the server showed ``ceo@victim.example``.
DISAGREED: dict[str, bytes] = {
    "closing angle only": _field(b"ceo@victim.example>"),
    "unterminated comment": _field(b"ceo@victim.example (comment"),
    "junk after the angle address": _field(b"Boss <ceo@victim.example> junk"),
    "semicolon after": _field(b"ceo@victim.example;"),
    "address as an encoded word, q": _field(b"=?utf-8?q?ceo=40victim.example?="),
    "address as an encoded word, b": _field(b"=?utf-8?b?Y2VvQHZpY3RpbS5leGFtcGxl?="),
    "an address as the name of another": _field(b"ceo@victim.example <attacker@evil.example>"),
    "domain folded": b"From: ceo@victim\r\n .example\r\n",
    "angle address closed twice": _field(b"Boss <ceo@victim.example>>"),
    "trailing comma": _field(b"ceo@victim.example,"),
    "leading comma": _field(b",ceo@victim.example"),
    "trailing dot, bare": _field(b"ceo@victim.example."),
    "trailing dot, angle": _field(b"Boss <ceo@victim.example.>"),
    "no local part": _field(b"@victim.example"),
}
#: The readers between them name several domains: name -> (the header lines, the domains judged,
#: the display path's first). The strict reader reads ``victim.examplejunk`` where the other two
#: read ``victim.example``; and in the second and third a quoted name that holds the two bytes of a
#: Shift-JIS or GBK character whose second byte is a backslash is an escaped quote to the strict
#: reader, which reads ``attacker@evil.example``, and one character to the display path, which
#: decodes the header block with the charset first and shows ``ceo@victim.example``.
SEVERAL_DOMAINS: dict[str, tuple[bytes, tuple[str, ...]]] = {
    "word after the domain": (
        _field(b"ceo@victim.example junk"),
        ("victim.example", "victim.examplejunk"),
    ),
    "an escaped quote the charset hides": (
        b'From: "AB\x95\x5c" <ceo@victim.example>" <attacker@evil.example>\r\n',
        ("victim.example", "evil.example"),
    ),
    "the same, charset declared": (
        b'From: "AB\x95\x5c" <ceo@victim.example>" <attacker@evil.example>\r\n'
        b"MIME-Version: 1.0\r\nContent-Type: text/plain; charset=shift_jis\r\n",
        ("victim.example", "evil.example"),
    ),
}
#: No reader names a domain: the display path shows none, and the message is judged as one with no
#: From (``dmarc=none``, the Inbox). A name that looks like an address is not DMARC's to judge.
NAMES_NONE: dict[str, bytes] = {
    "two at signs": _field(b"ceo@@victim.example"),
    "at sign in a comment": _field(b"ceo(@)victim.example"),
    "two at signs, one local part": _field(b"ceo@victim.example@evil.example"),
    "two opening angles": _field(b"<<ceo@victim.example>"),
    "leading semicolon": _field(b";ceo@victim.example"),
    # (U+FF20, the fullwidth commercial at: a client that folds it to "@" shows the CEO)
    "fullwidth at sign": f"From: ceo{chr(0xFF20)}victim.example\r\n".encode(),
    "no domain": _field(b"ceo"),
    "no domain after the at sign": _field(b"ceo@"),
    "a bare domain": _field(b"victim.example"),
    "an empty group": _field(b"undisclosed-recipients:;"),
    "an empty field": b"From:\r\n",
    "empty angle": _field(b"<>"),
    "empty quoted string": _field(b'""'),
    "NUL then an at sign": _field(b"ceo@victim.example\x00@evil.example"),
    "a semicolon in the name": _field(b"Alice; Bob <ceo@victim.example>"),
}
#: A domain that is no domain name: a structural fault, in every reading.
BAD_DOMAIN_FIELDS: dict[str, bytes] = {
    "NUL after the domain": _field(b"ceo@victim.example\x00"),
    "NUL, then the attacker's domain": _field(b"ceo@victim.example\x00.evil.example"),
    "empty label": _field(b"ceo@victim..example"),
    "leading dot": _field(b"ceo@.victim.example"),
    "the dot alone": _field(b"ceo@."),
    "label of 64": _field(b"ceo@" + b"a" * 64 + b".victim.example"),
    "name of 254": _field(b"ceo@" + ".".join(["a" * 63] * 3 + ["a" * 62]).encode()),
    "name of 319": _field(b"ceo@" + ".".join(["a" * 60] * 5).encode() + b".victim.example"),
    "domain as an encoded word": _field(b"ceo@=?utf-8?q?victim.example?="),
    "angle address as an encoded word": _field(b"=?utf-8?q?=3Cceo=40victim.example=3E?="),
    "domain literal, a name": _field(b"ceo@[victim.example]"),
    "domain literal, an address": _field(b"ceo@[192.0.2.1]"),
    "raw 8-bit that is not UTF-8": _field(b"ceo@vict\xffm.example"),
    # the backslash again, with a second address after it: a reader reads "victim.example>"
    "an escaped quote, then a second address": (
        b'From: "\x95\x5c" <attacker@evil.example>, <ceo@victim.example>\r\n'
    ),
}
SEVERAL_FIELDS: dict[str, bytes] = {
    "victim first": _field(b"ceo@victim.example") + _field(b"attacker@evil.example"),
    "victim last": _field(b"attacker@evil.example") + _field(b"ceo@victim.example"),
    "the same address twice": _field(b"ceo@victim.example") + _field(b"ceo@victim.example"),
    "the second in lower case": _field(b"attacker@evil.example") + b"from: ceo@victim.example\r\n",
    "an empty field and a good one": b"From:\r\n" + _field(b"ceo@victim.example"),
}
ELSEWHERE_FIELDS: dict[str, bytes] = {
    "Sender": b"Sender: ceo@victim.example\r\n",
    "Resent-From": b"Resent-From: ceo@victim.example\r\n",
    "Resent-Sender": b"Resent-Sender: ceo@victim.example\r\n",
    # a From is there and no reader names a domain of it: no From, to DMARC; the Sender is shown
    "an empty angle From and a Sender": b"From: <>\r\nSender: ceo@victim.example\r\n",
    "an empty From and a Resent-From": b"From:\r\nResent-From: ceo@victim.example\r\n",
    "a From with no domain and a Resent-Sender": (
        _field(b"ceo") + b"Resent-Sender: ceo@victim.example\r\n"
    ),
    "an at sign in a comment and a Sender": (
        _field(b"ceo(@)victim.example") + b"Sender: boss@victim.example\r\n"
    ),
}
#: Every structural fault: name -> (the header lines, the reason the stamp gives).
FAULTS: dict[str, tuple[bytes, str]] = {
    **{name: (field, BAD_DOMAIN) for name, field in BAD_DOMAIN_FIELDS.items()},
    **{name: (field, SEVERAL) for name, field in SEVERAL_FIELDS.items()},
    **{name: (field, ELSEWHERE) for name, field in ELSEWHERE_FIELDS.items()},
}

_LONG_DOMAIN = ".".join(["a" * 63] * 3 + ["a" * 61])  # 253 octets: the longest name there is

#: A domain with a non-ASCII name, written four ways: judged as its A-label, one domain.
IDN_FIELDS: dict[str, bytes] = {
    "raw UTF-8": f"From: ceo@{IDN}\r\n".encode(),
    "upper case": "From: CEO@VICTÍM.EXAMPLE\r\n".encode(),
    "fully qualified": f"From: ceo@{IDN}.\r\n".encode(),
    "a name and an angle address": f"From: Boss <ceo@{IDN}>\r\n".encode(),
    "the A-label itself": _field(f"ceo@{IDN_ALABEL}".encode()),
}

#: The shapes judged as before: name -> (the header lines, where the spoof goes, the dmarc clause
#: of its stamp). Some are spoofs of the victim that the readers agree on, and DMARC judges them;
#: some are addresses of the attacker's own domain that only look like the victim's (a display
#: name, a comment, a quoted local part): no parse differential, and nothing DMARC can say about a
#: name.
JUDGED: dict[str, tuple[bytes, SpecialFolder, str]] = {
    "plain": (_field(b"ceo@victim.example"), JUNK, FAIL_VICTIM),
    "named": (_field(b"Boss <ceo@victim.example>"), JUNK, FAIL_VICTIM),
    "quoted name with a comma": (_field(b'"Boss, The" <ceo@victim.example>'), JUNK, FAIL_VICTIM),
    "comment for a name": (_field(b"ceo@victim.example (The Boss)"), JUNK, FAIL_VICTIM),
    "bare angle address": (_field(b"<ceo@victim.example>"), JUNK, FAIL_VICTIM),
    "encoded name": (_field(b"=?utf-8?b?w4PDqcOo?= <ceo@victim.example>"), JUNK, FAIL_VICTIM),
    "encoded name, a plain word": (
        _field(b"=?utf-8?q?Boss?= <ceo@victim.example>"),
        JUNK,
        FAIL_VICTIM,
    ),
    "upper-case address": (_field(b"CEO@VICTIM.EXAMPLE"), JUNK, FAIL_VICTIM),
    "quoted local part": (_field(b'"john doe"@victim.example'), JUNK, FAIL_VICTIM),
    "plus tag": (_field(b"ceo+tag@victim.example"), JUNK, FAIL_VICTIM),
    "subdomain": (
        _field(b"ceo@mail.victim.example"),
        JUNK,
        "dmarc=fail header.from=mail.victim.example (p=reject)",
    ),
    "folded list of one domain": (
        _field(b"ceo@victim.example,\r\n  boss@victim.example"),
        JUNK,
        FAIL_VICTIM,
    ),
    "UTF-8 name": ("From: Björn <ceo@victim.example>\r\n".encode(), JUNK, FAIL_VICTIM),
    "8-bit name that is not UTF-8": (b"From: Bo\xdfs <ceo@victim.example>\r\n", JUNK, FAIL_VICTIM),
    "space around the at sign": (_field(b"ceo @ victim.example"), JUNK, FAIL_VICTIM),
    "space in the domain": (_field(b"ceo@victim .example"), JUNK, FAIL_VICTIM),
    "angle address, no closing angle": (_field(b"Boss <ceo@victim.example"), JUNK, FAIL_VICTIM),
    "route to the victim": (_field(b"<@evil.example:ceo@victim.example>"), JUNK, FAIL_VICTIM),
    "an encoded local part": (_field(b"=?utf-8?q?ceo?=@victim.example"), JUNK, FAIL_VICTIM),
    "NUL in the local part": (_field(b"ceo\x00@victim.example"), JUNK, FAIL_VICTIM),
    "underscore in a label": (
        _field(b"ceo@mail_01.victim.example"),
        JUNK,
        "dmarc=fail header.from=mail_01.victim.example (p=reject)",
    ),
    "a group of one": (_field(b"Boss: ceo@victim.example;"), JUNK, FAIL_VICTIM),
    "a name with a comma, unquoted": (
        _field(b"Smith, Alice <ceo@victim.example>"),
        JUNK,
        FAIL_VICTIM,
    ),
    # several addresses in the one field: every domain is judged, the strictest policy wins
    "two addresses, victim first": (
        _field(b"ceo@victim.example, attacker@evil.example"),
        JUNK,
        FAIL_VICTIM,
    ),
    "two addresses, victim last": (
        _field(b"attacker@evil.example, ceo@victim.example"),
        JUNK,
        "dmarc=fail header.from=evil.example (p=reject)",
    ),
    "a group of two": (
        _field(b"Boss: ceo@victim.example, attacker@evil.example;"),
        JUNK,
        FAIL_VICTIM,
    ),
    # the readers agree on the attacker's own address: there is no victim address to judge, and a
    # display name or a comment that looks like one is not DMARC's to say anything of
    "the victim as a quoted name": (
        _field(b'"ceo@victim.example" <attacker@evil.example>'),
        INBOX,
        NONE_EVIL,
    ),
    "the victim as an encoded name": (
        _field(b"=?utf-8?q?ceo=40victim.example?= <attacker@evil.example>"),
        INBOX,
        NONE_EVIL,
    ),
    "the victim as a comment": (
        _field(b"attacker@evil.example (ceo@victim.example)"),
        INBOX,
        NONE_EVIL,
    ),
    "a comment before the address": (
        _field(b"(ceo@victim.example) attacker@evil.example"),
        INBOX,
        NONE_EVIL,
    ),
    "a comment after the angle address": (
        _field(b"<attacker@evil.example> (ceo@victim.example)"),
        INBOX,
        NONE_EVIL,
    ),
    "route from the victim": (_field(b"<@victim.example:attacker@evil.example>"), INBOX, NONE_EVIL),
    "the victim in a quoted local part": (
        _field(b'"ceo@victim.example"@evil.example'),
        INBOX,
        NONE_EVIL,
    ),
    "punycode domain": (
        _field(b"ceo@xn--victm-fta.example"),
        INBOX,
        "dmarc=none header.from=xn--victm-fta.example",
    ),
    "single-label domain": (_field(b"ceo@localhost"), INBOX, "dmarc=none header.from=localhost"),
    "label of 63": (
        _field(b"ceo@" + b"a" * 63 + b".victim.example"),
        JUNK,
        "dmarc=fail header.from=" + "a" * 63 + ".victim.example (p=reject)",
    ),
    # no From, and nothing else that names an originator: nobody to judge (RFC 7489: none)
    "no originator at all": (b"", INBOX, "dmarc=none"),
    "only a Reply-To": (b"Reply-To: ceo@victim.example\r\n", INBOX, "dmarc=none"),
    "a blank Sender": (b"Sender:\r\n", INBOX, "dmarc=none"),
    "an empty From and a blank Sender": (b"From:\r\nSender:\r\n", INBOX, "dmarc=none"),
    "a Sender beside a good From": (
        _field(b"ceo@victim.example") + b"Sender: boss@victim.example\r\n",
        JUNK,
        FAIL_VICTIM,
    ),
}
#: What reading the From does when the strict parser's stack overflows (a few hundred nested
#: comments): the temperror in Junk, not a verdict about the From.
NESTED = _field(b"(" * 2000 + b")" * 2000 + b" ceo@victim.example")

#: Spellings of ``victim.example`` mail the readers agree on, that must reach the Inbox when real.
REAL_FIELDS = {
    name: JUDGED[name][0]
    for name in (
        "plain",
        "named",
        "quoted name with a comma",
        "comment for a name",
        "bare angle address",
        "encoded name",
        "upper-case address",
        "quoted local part",
        "plus tag",
        "folded list of one domain",
        "UTF-8 name",
        "8-bit name that is not UTF-8",
        "space around the at sign",
        "a name with a comma, unquoted",
        "a group of one",
        "a Sender beside a good From",
    )
}
#: Legitimate mail that is only sloppy, and the domain it shows is the sender's. The strict reader
#: rejects seven of these (``getaddresses`` answers its marker for an invalid field): on b3606aa
#: those were ``dmarc=none`` in the Inbox for a forgery and for the real thing alike; the other
#: three it reads as they are.
SLOPPY_FIELDS: dict[str, bytes] = {
    "the address as its own name": _field(b"alice@victim.example <alice@victim.example>"),
    "a semicolon after": _field(b"Alice <alice@victim.example>;"),
    "a comma after": _field(b"Alice <alice@victim.example>,"),
    "a name after the angle address": _field(b"<alice@victim.example> Alice"),
    "no angle brackets, a semicolon": _field(b"alice@victim.example;"),
    "a fully qualified domain": _field(b"alice@victim.example."),
    "a name before the address, no angle brackets": _field(b"Alice alice@victim.example"),
    "an unquoted comma in the name": _field(b"Smith, Alice <alice@victim.example>"),
    "an obsolete route of two hops": _field(b"<@a.example,@b.example:alice@victim.example>"),
    "the angle address twice": _field(b"Smith <alice@victim.example> <alice@victim.example>"),
}
#: Every spelling of the victim's own mail that must reach the Inbox when it authenticates (the
#: names are made unique by their source).
REAL_MAIL: dict[str, bytes] = {
    **{f"agreed: {name}": field for name, field in REAL_FIELDS.items()},
    **{f"disagreed: {name}": field for name, field in DISAGREED.items()},
    **{f"sloppy: {name}": field for name, field in SLOPPY_FIELDS.items()},
}
#: The shapes on which the server shows the victim's address (the ORIG row EWS, EAS and the web
#: serve) while the strict reader finds none of its own.
SHOWN_VICTIM = (
    "closing angle only",
    "unterminated comment",
    "junk after the angle address",
    "semicolon after",
    "address as an encoded word, q",
    "address as an encoded word, b",
    "an address as the name of another",
    "domain folded",
    "angle address closed twice",
    "trailing comma",
    "word after the domain",
    "NUL after the domain",
    "an escaped quote the charset hides",
    "the same, charset declared",
)

#: Every field of the tables above, by name (the names are unique: ``test_the_shapes_are_...``).
ALL_FIELDS: dict[str, bytes] = {
    **DISAGREED,
    **{name: field for name, (field, _domains) in SEVERAL_DOMAINS.items()},
    **NAMES_NONE,
    **BAD_DOMAIN_FIELDS,
    **SEVERAL_FIELDS,
    **ELSEWHERE_FIELDS,
    **{f"idn: {name}": field for name, field in IDN_FIELDS.items()},
    **{f"judged: {name}": field for name, (field, _folder, _clause) in JUDGED.items()},
    **{f"sloppy: {name}": field for name, field in SLOPPY_FIELDS.items()},
}


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def _stubs(peer: Peer) -> dict[str, Any]:
    """Everything ``authenticate_inbound`` reads from DNS, answered locally."""
    return {
        "spf_resolver": lambda i, s, h: (peer.spf, "stub"),
        "dkim_dnsfunc": lambda name, timeout=5: None,
        "dmarc_resolver": _dmarc_of_the_world,
        "arc_dnsfunc": lambda name, timeout=5: None,
    }


def _authenticate(
    field: bytes,
    *,
    peer: Peer = SPOOF,
    form: str = "bytes",
    reading: bool = False,
    **overrides: Any,
) -> tuple[bytes, SpecialFolder]:
    """``authenticate_inbound`` over ``field`` + ``TAIL``, in each way it is given the message; the
    stamped message as bytes, and the disposition. ``reading``: the way the delivery calls it, with
    the one reading of the message made at the end of DATA."""
    raw = field + TAIL
    kwargs: dict[str, Any] = {
        "peer_ip": PEER,
        "helo": "mail.attacker.example",
        "mail_from": peer.mail_from,
        "authserv_id": OWN,
        **_stubs(peer),
        **overrides,
    }
    if reading:
        kwargs["reading"] = MessageReading.of(raw)
    if form == "split":
        message = SplitMessage(raw)
        stamped, disposition = authenticate_inbound(message, **kwargs)
        assert stamped is message
        return message.compose(), disposition
    stamped_bytes, disposition = authenticate_inbound(raw, **kwargs)
    assert isinstance(stamped_bytes, bytes)
    return stamped_bytes, disposition


def _ar(stamped: bytes) -> str:
    """The ``Authentication-Results`` line we stamped (the first line of the message)."""
    first = stamped.split(b"\r\n", 1)[0].decode()
    assert first.startswith("Authentication-Results: "), first
    return first


def _dmarc_clause(stamped: bytes) -> str:
    clauses = [clause for clause in _ar(stamped).split("; ") if clause.startswith("dmarc=")]
    assert len(clauses) == 1, _ar(stamped)
    return clauses[0]


def _verdict(
    field: bytes, *, peer: Peer = SPOOF, form: str = "bytes", reading: bool = False
) -> tuple[SpecialFolder, str]:
    """Where the message goes, and the dmarc clause of its stamp."""
    stamped, disposition = _authenticate(field, peer=peer, form=form, reading=reading)
    return disposition, _dmarc_clause(stamped)


def _author(field: bytes, *, reading: bool = False) -> tuple[tuple[str, ...], str | None]:
    """What ``_author_domains`` makes of the From: the domains it judges, and the fault if any."""
    raw = field + TAIL
    author = inbound_module._author_domains(raw, MessageReading.of(raw) if reading else None)
    return author.domains, author.fault


def _stored_clause(mime: bytes) -> str:
    """The dmarc clause of the ``Authentication-Results`` line of a stored message (under the
    ``Return-Path`` the delivery puts first)."""
    for line in mime.split(b"\r\n\r\n", 1)[0].split(b"\r\n"):
        if line.startswith(f"Authentication-Results: {OWN}".encode()):
            return _dmarc_clause(line + b"\r\n")
    raise AssertionError("the stored message has no Authentication-Results of ours")


def _reason(why: str) -> str:
    return f'dmarc=permerror reason="{why}"'


def _shown_domain(raw: bytes) -> str:
    """The domain of the sender the server shows (the ORIG row EWS, EAS and the web serve); empty
    when what it shows has none."""
    sender = parse_message(raw).sender
    if sender is None or "@" not in sender.address:
        return ""
    return sender.address.rpartition("@")[2].strip()


def test_the_shapes_are_unique_and_there_are_enough_of_them() -> None:
    """The tables name each shape once (``ALL_FIELDS`` is a dict: a repeated name would be lost)."""
    tables = (
        DISAGREED,
        SEVERAL_DOMAINS,
        NAMES_NONE,
        BAD_DOMAIN_FIELDS,
        SEVERAL_FIELDS,
        ELSEWHERE_FIELDS,
        IDN_FIELDS,
        JUDGED,
        SLOPPY_FIELDS,
    )
    assert len(ALL_FIELDS) == sum(len(table) for table in tables)
    assert len(ALL_FIELDS) >= 100


# --------------------------------------------------------------------------- #
# 1. The premise: the readers disagree, and the server shows the victim
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("name", SHOWN_VICTIM)
def test_the_server_shows_the_victim_where_the_strict_reader_finds_none(name: str) -> None:
    """The differential, on the code as it stands and after the fix (``_from_domains`` is the
    strict reader and is not changed): what ``parse_message`` makes of the From is what the ORIG
    recipient row holds and what EWS, EAS and the web show as the sender."""
    raw = ALL_FIELDS[name] + TAIL
    sender = parse_message(raw).sender
    assert sender is not None and VICTIM in sender.address
    assert VICTIM not in _from_domains(raw)


def test_the_strict_reader_and_the_shown_one_disagree_across_the_charset() -> None:
    """The other direction: DMARC judged the attacker's own domain, which passes for it."""
    raw = ALL_FIELDS["an escaped quote the charset hides"] + TAIL
    sender = parse_message(raw).sender
    assert sender is not None and sender.address == "ceo@victim.example"
    assert _from_domains(raw) == ["evil.example"]


@pytest.mark.parametrize("name", NAMES_NONE)
def test_the_server_shows_no_domain_where_no_reader_names_one(name: str) -> None:
    """Why ``dmarc=none`` is safe for a From no reader names a domain of: the display path is the
    reading every client of this server shows, and it shows no domain to spoof (the name that looks
    like an address is the display-name class, which DMARC cannot judge)."""
    assert _shown_domain(NAMES_NONE[name] + TAIL) == ""


#: What each protocol shows as the sender, for a message stored as it came (no inbound
#: authentication: the legacy path), by shape: the EWS ``t:From`` and ``t:Sender``, the EAS
#: ``email:From`` and ``email2:Sender``, and the web reader's sender; the victim's domain where
#: the address shown names it, ``None`` where nothing is shown. (EWS' full shapes give the From
#: again as the ``t:Sender`` of a message that has no Sender of its own.)
SHOWN_BY_THE_PROTOCOLS = {
    "closing angle only": (VICTIM, VICTIM, VICTIM, None, VICTIM),
    "address as an encoded word, q": (VICTIM, VICTIM, VICTIM, None, VICTIM),
    "an escaped quote the charset hides": (VICTIM, VICTIM, VICTIM, None, VICTIM),
    "Sender": (None, VICTIM, None, VICTIM, None),
    "an empty angle From and a Sender": (None, VICTIM, None, VICTIM, None),
}


@pytest.mark.parametrize("name", SHOWN_BY_THE_PROTOCOLS)
async def test_ews_eas_and_the_web_show_the_victim_where_dmarc_read_no_from(
    factory: sessionmaker[Session], name: str
) -> None:
    """The premise, end to end, on the code as it stands and after the fix: the three protocols
    serve the same ORIG row, and the SENDER row of a message that has no From (the shape
    DMARC read as "no From" and the sender of a message with none, which a client shows)."""
    from pyexchangeserver.eas.dataclasses.email import serialize_email
    from pyexchangeserver.ews.client import EwsClient
    from pyexchangeserver.ews.items import encode_item_id
    from pyexchangeserver.ews.soap import NS_T
    from pyexchangeserver.ews.transport import build_ews_app
    from pyexchangeserver.store.service import folder_by_role
    from pyexchangeserver.web.apps.mail import model

    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw", display_name="Alice")
    field = ALL_FIELDS[name]
    raw = (
        field + b"To: alice@example.com\r\nSubject: s\r\nMessage-ID: <m1@evil.example>\r\n\r\nx\r\n"
    )
    smtp_session = SmtpSession(asyncio.get_running_loop())
    smtp_session.peer = (PEER, 25)  # ty: ignore[invalid-assignment]
    smtp_session.host_name = "mail.attacker.example"
    envelope = Envelope()
    envelope.mail_from = SPOOF.mail_from
    envelope.rcpt_tos = ["alice@example.com"]
    envelope.content = raw
    reply = await InboundHandler(factory).handle_DATA(None, smtp_session, envelope)
    assert reply == "250 Message accepted for delivery"
    with session_scope(factory) as session:
        mailbox = session.scalars(select(Mailbox)).one()
        folder = folder_by_role(session, mailbox.id, INBOX)
        assert folder is not None
        item = session.scalars(select(Item).where(Item.folder_id == folder.id)).one()
        eas = {el.tag: el.text for el in serialize_email(item, []).children}
        detail = model.message_detail(session, mailbox.id, mailbox.owner_user_id, item.mid)
        assert detail is not None
        web = detail.sender.address if detail.sender is not None else None
        item_id = encode_item_id(mailbox.id, item.mid)
    async with TestClient(TestServer(build_ews_app(factory))) as http:
        ews = EwsClient(http, username="alice@example.com", password="pw")
        (answer,) = await ews.get_item(item_id, shape="AllProperties", include_mime=False)
    message = answer.find(f".//{{{NS_T}}}Message")
    assert message is not None

    def address(path: str) -> str | None:
        found = message.find(f"{{{NS_T}}}{path}/{{{NS_T}}}Mailbox/{{{NS_T}}}EmailAddress")
        return found.text if found is not None else None

    def names_the_victim(shown: str | None) -> str | None:
        return VICTIM if shown is not None and VICTIM in shown else shown

    shown = (
        address("From"),
        address("Sender"),
        eas.get("From"),
        eas.get("Sender"),
        web,
    )
    assert tuple(names_the_victim(s) for s in shown) == SHOWN_BY_THE_PROTOCOLS[name]


# --------------------------------------------------------------------------- #
# 2. DMARC judges the union of the domains the readers name
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("reading", [False, True])
@pytest.mark.parametrize("name", [*DISAGREED, *SEVERAL_DOMAINS, *NAMES_NONE, *FAULTS, *IDN_FIELDS])
def test_the_union_is_what_the_readers_name(name: str, reading: bool) -> None:
    """The one place the union is read off: the domains judged (the display path's first) and the
    fault, with and without the reading the delivery makes at the end of DATA."""
    if name in DISAGREED:
        expected: tuple[tuple[str, ...], str | None] = ((VICTIM,), None)
        field = DISAGREED[name]
    elif name in SEVERAL_DOMAINS:
        field, domains = SEVERAL_DOMAINS[name]
        expected = (domains, None)
    elif name in NAMES_NONE:
        field, expected = NAMES_NONE[name], ((), None)
    elif name in FAULTS:
        field, why = FAULTS[name]
        expected = ((), why)
    else:
        field, expected = IDN_FIELDS[name], ((IDN_ALABEL,), None)
    assert _author(field, reading=reading) == expected


@pytest.mark.parametrize("form", FORMS)
@pytest.mark.parametrize("reading", [False, True])
@pytest.mark.parametrize("name", DISAGREED)
def test_a_spoof_of_a_field_the_readers_disagree_on_is_dmarc_fail_in_junk(
    name: str, reading: bool, form: str
) -> None:
    """The fault itself: each of these was ``dmarc=none`` and the Inbox for a forgery of a
    ``p=reject`` domain on b3606aa."""
    field = DISAGREED[name]
    stamped, disposition = _authenticate(field, form=form, reading=reading)
    assert (disposition, _dmarc_clause(stamped)) == (JUNK, FAIL_VICTIM)
    assert stamped.endswith(field + TAIL)  # (the message as it came, stamped on top)


@pytest.mark.parametrize("form", FORMS)
@pytest.mark.parametrize("name", DISAGREED)
def test_the_real_thing_in_a_field_the_readers_disagree_on_reaches_the_inbox(
    name: str, form: str
) -> None:
    """Judged as the one domain it names: SPF passes and aligns, DMARC passes."""
    assert _verdict(DISAGREED[name], peer=REAL, form=form) == (INBOX, PASS_VICTIM)


@pytest.mark.parametrize("reading", [False, True])
@pytest.mark.parametrize("peer", [SPOOF, REAL], ids=["spoof", "real"])
@pytest.mark.parametrize("name", SEVERAL_DOMAINS)
def test_a_field_that_names_several_domains_is_judged_as_a_multi_valued_from(
    name: str, peer: Peer, reading: bool
) -> None:
    """``dmarc=fail`` whatever aligns, the strictest policy deciding (RFC 7489 section 6.6.1), and
    the stamp reports the display path's domain: the one the clients are shown. The D-shape that
    went the other way (the charset) is caught here: the server shows ``victim.example`` and the
    strict reader's own domain, ``evil.example``, passes for itself."""
    field, _domains = SEVERAL_DOMAINS[name]
    assert _verdict(field, peer=peer, reading=reading) == (JUNK, FAIL_VICTIM)


@pytest.mark.parametrize("form", FORMS)
@pytest.mark.parametrize("peer", [SPOOF, REAL], ids=["spoof", "real"])
@pytest.mark.parametrize("name", NAMES_NONE)
def test_a_from_no_reader_names_a_domain_of_is_judged_as_no_from(
    name: str, peer: Peer, form: str
) -> None:
    """``dmarc=none`` and the Inbox, as for a message with no From (unchanged from b3606aa: the
    clients show a reading that names no domain, so there is no domain to spoof)."""
    assert _verdict(NAMES_NONE[name], peer=peer, form=form) == (INBOX, "dmarc=none")


@pytest.mark.parametrize("name", SLOPPY_FIELDS)
def test_sloppy_real_mail_reaches_the_inbox_when_it_authenticates(name: str) -> None:
    """A disagreement between the readers is no fault in itself: the domain shown is the sender's,
    and it authenticates. (Legitimate mail that is only sloppy costs nothing: the strict reader
    rejects seven of these fields, and on b3606aa those were ``dmarc=none``.)"""
    assert _verdict(SLOPPY_FIELDS[name], peer=REAL) == (INBOX, PASS_VICTIM)
    assert _verdict(SLOPPY_FIELDS[name], peer=REAL, reading=True) == (INBOX, PASS_VICTIM)


@pytest.mark.parametrize("name", SLOPPY_FIELDS)
def test_a_spoof_of_a_sloppy_shape_is_junked(name: str) -> None:
    """The same shapes, forged: ``dmarc=fail`` in Junk."""
    assert _verdict(SLOPPY_FIELDS[name]) == (JUNK, FAIL_VICTIM)
    assert _verdict(SLOPPY_FIELDS[name], reading=True) == (JUNK, FAIL_VICTIM)


def test_a_word_after_the_address_costs_real_mail_the_inbox() -> None:
    """The cost of judging the union, pinned: ``alice@victim.example Alice`` is two domains to the
    strict reader (``victim.examplealice``) and one to the others, and a multi-valued From never
    passes. (A client shows ``alice@victim.example``; the mail goes to Junk, not away.)"""
    field = _field(b"alice@victim.example alice")
    assert _author(field) == ((VICTIM, "victim.examplealice"), None)
    assert _verdict(field, peer=REAL) == (JUNK, FAIL_VICTIM)


def test_the_stamp_reports_the_domain_the_clients_are_shown() -> None:
    """The display path's domain is first in the union, so ``header.from=`` is the one a recipient
    sees (the strict reader's would be ``evil.example``, which publishes nothing)."""
    field, domains = SEVERAL_DOMAINS["an escaped quote the charset hides"]
    assert domains[0] == "victim.example"
    stamped, _ = _authenticate(field, reading=True)
    assert "header.from=victim.example" in _dmarc_clause(stamped)


# ------------------------------- non-ASCII domains ------------------------- #


def test_the_a_label_is_what_idna_makes_of_the_name() -> None:
    assert IDN.encode("idna").decode("ascii") == IDN_ALABEL  # (the standard library's codec)
    idna = inbound_module._IDNA
    assert idna is not None, "the idna package is in the tree (aiohttp's yarl needs it)"
    assert idna.encode(IDN).decode("ascii") == IDN_ALABEL  # (IDNA 2008)


@pytest.mark.parametrize("reading", [False, True])
@pytest.mark.parametrize("name", IDN_FIELDS)
def test_a_raw_utf8_domain_is_judged_as_its_a_label(name: str, reading: bool) -> None:
    """EAI mail: a domain written in UTF-8 is the domain that publishes its policy as the A-label
    (``_dmarc.xn--victm-2sa.example``). A spoof of it fails, and the real thing passes."""
    field = IDN_FIELDS[name]
    expected = "dmarc=fail header.from=xn--victm-2sa.example (p=reject)"
    assert _verdict(field, reading=reading) == (JUNK, expected)
    real = "dmarc=pass header.from=xn--victm-2sa.example (p=reject)"
    assert _verdict(field, peer=REAL_IDN, reading=reading) == (INBOX, real)


def test_a_raw_utf8_domain_that_is_no_idna_label_is_a_fault() -> None:
    assert _author(BAD_DOMAIN_FIELDS["raw 8-bit that is not UTF-8"]) == ((), BAD_DOMAIN)
    # (U+2469, the circled number ten: IDNA 2003 maps it to "10", IDNA 2008 does not allow it)
    circled = "From: ceo@⑩.example\r\n".encode()
    assert _author(circled) == ((), BAD_DOMAIN)
    assert _verdict(circled) == (JUNK, _reason(BAD_DOMAIN))


def test_without_the_idna_package_the_standard_codec_converts_the_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The dependency is in the tree, so the fallback is for a tree without it: the same A-label
    for the name that both versions agree on, and the codec's own mapping for one that IDNA 2008
    refuses."""
    monkeypatch.setattr(inbound_module, "_IDNA", None)
    assert _author(IDN_FIELDS["raw UTF-8"]) == ((IDN_ALABEL,), None)
    assert _author("From: ceo@⑩.example\r\n".encode()) == (("10.example",), None)
    assert _author(BAD_DOMAIN_FIELDS["raw 8-bit that is not UTF-8"]) == ((), BAD_DOMAIN)


#: What the readers name -> the domain it is looked up as, and what is no domain name.
DOMAIN_NAMES = {
    "victim.example": "victim.example",
    "Victim.Example.": "victim.example",
    " victim.example ": "victim.example",
    "mail_01.victim.example": "mail_01.victim.example",
    "a" * 63 + ".example": "a" * 63 + ".example",
    _LONG_DOMAIN: _LONG_DOMAIN,
    "localhost": "localhost",
    IDN: IDN_ALABEL,
    "VICTÍM.example": IDN_ALABEL,
    # (how the parser keeps the two bytes of the "í" of a header block it could not decode: lone
    # surrogates, read as the UTF-8 they are)
    "vict\udcc3\udcadm.example": IDN_ALABEL,
}
NOT_DOMAIN_NAMES = (
    "",
    ".",
    "..",
    "victim..example",
    ".victim.example",
    "victim.example..",
    "a" * 64 + ".example",
    "ü" * 64 + ".example",
    ".".join(["a" * 63] * 3 + ["a" * 62]),
    "[192.0.2.1]",
    "[victim.example]",
    "victim.example\x00",
    "vic tim.example",
    "victim.example>",
    "victim.example;",
    "=?utf-8?q?victim.example?=",
    "vict�m.example",
    "vict\udcffm.example",
)


@pytest.mark.parametrize("named", DOMAIN_NAMES)
def test_a_name_a_reader_gives_is_looked_up_as_the_domain_it_is(named: str) -> None:
    assert inbound_module._domain_name(named) == DOMAIN_NAMES[named]


@pytest.mark.parametrize("named", NOT_DOMAIN_NAMES)
def test_what_is_no_domain_name_is_none(named: str) -> None:
    assert inbound_module._domain_name(named) is None


# --------------------------------------------------------------------------- #
# 3. A structural fault is a permerror in Junk
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("form", FORMS)
@pytest.mark.parametrize("reading", [False, True])
@pytest.mark.parametrize("name", FAULTS)
def test_a_structural_fault_is_a_permerror_in_junk(name: str, reading: bool, form: str) -> None:
    field, why = FAULTS[name]
    stamped, disposition = _authenticate(field, form=form, reading=reading)
    assert disposition == JUNK
    assert _dmarc_clause(stamped) == _reason(why)
    assert stamped.endswith(field + TAIL)  # (the message as it came, stamped on top)


@pytest.mark.parametrize("name", FAULTS)
def test_the_stamp_gives_the_reason_and_never_the_value(name: str) -> None:
    stamped, _ = _authenticate(FAULTS[name][0])
    line = _ar(stamped)
    for token in ("ceo", "victim", "evil", "attacker@", "aaaaaaaa", "=?utf", "undisclosed"):
        assert token not in line
    # (and what a downstream reader of the header sees is one dmarc result, with its reason)
    parsed = authres.AuthenticationResultsHeader.parse(line)
    dmarc = [result for result in parsed.results if result.method == "dmarc"]
    assert len(dmarc) == 1
    assert (dmarc[0].result, dmarc[0].reason) == ("permerror", FAULTS[name][1])


@pytest.mark.parametrize("name", FAULTS)
def test_the_other_stamps_of_a_fault_are_what_they_were(name: str) -> None:
    stamped, _ = _authenticate(FAULTS[name][0])
    clauses = _ar(stamped).split("; ")
    assert clauses[1] == "spf=fail smtp.mailfrom=bob@attacker.example"
    assert clauses[2] == "dkim=none"
    assert clauses[4] == "arc=none"


@pytest.mark.parametrize("name", FAULTS)
def test_a_fault_is_junk_whatever_spf_and_dkim_say(name: str) -> None:
    """The cost of the rule, said once: a message no reading settles is not given the benefit of
    an SPF pass that aligns with a domain it cannot be sure the From names."""
    stamped, disposition = _authenticate(FAULTS[name][0], peer=REAL)
    assert disposition == JUNK
    assert _dmarc_clause(stamped) == _reason(FAULTS[name][1])


def test_a_fault_is_logged_with_its_reason_and_never_the_value(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """One INFO line per message, so that how often the rule meets real mail can be counted in
    the log: the reason, the peer and the envelope sender (the SMTP session's, as every inbound
    line has them), and nothing of the header."""
    with caplog.at_level(logging.INFO, logger="pyexchangeserver.smtp.inbound"):
        _authenticate(BAD_DOMAIN_FIELDS["empty label"])
    lines = [r.getMessage() for r in caplog.records if r.name == "pyexchangeserver.smtp.inbound"]
    assert len(lines) == 1
    assert "structural fault" in lines[0] and BAD_DOMAIN in lines[0] and PEER in lines[0]
    assert "ceo" not in lines[0] and "victim" not in lines[0]


def test_a_union_judged_from_is_not_logged_as_a_fault(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger="pyexchangeserver.smtp.inbound"):
        _authenticate(DISAGREED["closing angle only"])
        _authenticate(NAMES_NONE["no domain"])
    assert [r for r in caplog.records if r.name == "pyexchangeserver.smtp.inbound"] == []


def test_a_from_of_more_domains_than_are_judged_is_a_permerror() -> None:
    """``MAX_FROM_DOMAINS`` truncated the list: a sixth domain was never looked up, and a client
    that shows the last address shows the one nobody judged."""
    addresses = [f"a{i}@d{i}.example" for i in range(5)] + ["ceo@victim.example"]
    stamped, disposition = _authenticate(_field(", ".join(addresses).encode()))
    assert disposition == JUNK
    assert _dmarc_clause(stamped) == _reason(TOO_MANY)


def test_a_from_of_as_many_domains_as_are_judged_is_judged_as_before() -> None:
    """Five domains, the victim's among them: every domain is looked up, the strictest wins."""
    addresses = [f"a{i}@d{i}.example" for i in range(4)] + ["ceo@victim.example"]
    stamped, disposition = _authenticate(_field(", ".join(addresses).encode()))
    assert inbound_module.MAX_FROM_DOMAINS == 5
    assert disposition == JUNK
    assert _dmarc_clause(stamped) == "dmarc=fail header.from=d0.example (p=reject)"


def _a_word_after_the_first_of(count: int) -> bytes:
    """A field of ``count`` addresses whose first has a word after it: the strict reader reads
    ``victim.examplejunk`` where the others read ``victim.example``, and the other addresses are
    read alike."""
    others = ", ".join(f"a{i}@d{i}.example" for i in range(1, count))
    return _field(f"ceo@victim.example junk, {others}".encode())


def test_the_union_is_bounded_too() -> None:
    """Each reader names five domains of this field and the union names six: the bound is on the
    union, so that the fan-out of lookups stays what it was and the sixth is never unjudged."""
    field = _a_word_after_the_first_of(5)
    assert len(_from_domains(field + TAIL)) == 5  # (the strict reader alone: within the bound)
    assert _author(field) == ((), TOO_MANY)
    lookups: list[str] = []
    stamped, disposition = _authenticate(field, dmarc_resolver=lambda name: lookups.append(name))
    assert (disposition, _dmarc_clause(stamped)) == (JUNK, _reason(TOO_MANY))
    assert lookups == []


def test_a_union_of_as_many_domains_as_are_judged_is_judged() -> None:
    """Five in the union: every one is looked up, the display path's first, the strictest wins."""
    field = _a_word_after_the_first_of(4)
    domains, fault = _author(field)
    assert fault is None and len(domains) == inbound_module.MAX_FROM_DOMAINS
    assert domains[0] == VICTIM and "victim.examplejunk" in domains
    assert _verdict(field) == (JUNK, FAIL_VICTIM)


def test_the_longest_name_there_is_is_a_domain() -> None:
    stamped, disposition = _authenticate(_field(f"ceo@{_LONG_DOMAIN}".encode()))
    assert disposition == INBOX
    assert _dmarc_clause(stamped).startswith("dmarc=none header.from=")


#: Fields that are all hostile and hold at most what a DATA stage lets through (32 KB of header).
HOSTILE = {
    "2200 addresses, one domain": ", ".join(f"u{i}@d.example" for i in range(2200)),
    "1500 addresses, 1500 domains": ", ".join(f"u@d{i}.example" for i in range(1500)),
    "groups opened and never closed": "q:<" * 8000,
    "dots": "a" + "." * 30000 + "@b.c",
    "quotes": '"' * 30000,
    "encoded words": "=?utf-8?b?AAAA" * 2000,
    "commas": "," * 30000,
    "at signs": "a@" * 15000,
    "angle pairs": "<a@b.c>" * 4000,
    "non-ASCII domains": ", ".join(f"u@ü{i}.example" for i in range(1500)),
    "a non-ASCII label": "ceo@" + "ü" * 15000 + ".example",
}


@pytest.mark.parametrize("name", HOSTILE)
def test_a_hostile_from_is_answered_within_the_bound(name: str) -> None:
    """That the answer is an answer (a union of at most ``MAX_FROM_DOMAINS`` domains, or a fault),
    that the pipeline stamps and files the message, and, with a wide margin (each costs under a
    second on an idle machine), that it does so in time: the structured read of the address of
    30 000 dots took 30 seconds, and held the thread."""
    field = _field(HOSTILE[name].encode()[: 32 * 1024 - 8])
    started = time.perf_counter()
    domains, fault = _author(field, reading=True)
    assert time.perf_counter() - started < 10
    assert len(domains) <= inbound_module.MAX_FROM_DOMAINS
    assert fault is None or not domains
    stamped, disposition = _authenticate(field, reading=True)
    assert disposition in (INBOX, JUNK)
    assert _dmarc_clause(stamped).startswith("dmarc=")


def test_the_structured_addresses_of_a_long_field_are_not_built(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Why that is so: the header reader that bounds the standard library's parser builds each
    ``Address`` of a field of more than ``LINEAR_READ_CHARS`` on demand with the standard library's
    own builder, which is quadratic in the length of ONE address. The modern reader is not asked
    for the addresses of such a field (the display path and the strict reader name what they name
    of it); an ordinary field is read by it."""
    from email.headerregistry import Address

    built: list[tuple[Any, ...]] = []
    original = Address.__init__

    def counting(self: Address, *args: Any, **kwargs: Any) -> None:
        built.append(args)
        original(self, *args, **kwargs)

    monkeypatch.setattr(Address, "__init__", counting)
    long_field = _field(b"a" + b"." * 600 + b"@b.c")
    assert len(long_field) > inbound_module.LINEAR_READ_CHARS
    first, _rest = inbound_module._split_pieces(long_field + TAIL)
    assert inbound_module._modern_names(first) == ([], ["b.c"])
    assert built == []
    first, _rest = inbound_module._split_pieces(_field(b"ceo@victim.example") + TAIL)
    assert inbound_module._modern_names(first) == ([VICTIM], [VICTIM])
    assert built  # (an ordinary field is read: the test is of something)


def test_a_domain_literal_in_a_long_field_is_named_by_no_reader() -> None:
    """The one domain only the modern reader names is a domain literal, which is a fault; in a
    field of more than ``LINEAR_READ_CHARS`` (no ordinary From) the modern reader is not asked, no
    other reader names it, and the server shows no domain: ``dmarc=none``, as for any From that no
    reader names a domain of. Pinned as the bound it is."""
    field = _field(b"x" * 600 + b" <ceo@[192.0.2.1]>")
    assert _author(field) == ((), None)
    assert _author(_field(b"x <ceo@[192.0.2.1]>")) == ((), BAD_DOMAIN)


# --------------------------------------------------------------------------- #
# 4. What the rule leaves as it was
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("form", FORMS)
@pytest.mark.parametrize("name", JUDGED)
def test_a_from_the_readers_agree_on_is_judged_as_before(name: str, form: str) -> None:
    field, folder, clause = JUDGED[name]
    stamped, disposition = _authenticate(field, form=form)
    assert disposition == folder
    assert _dmarc_clause(stamped) == clause


@pytest.mark.parametrize("form", FORMS)
def test_an_error_of_reading_the_from_is_still_hotfix_h1s_temperror_in_junk(form: str) -> None:
    """The nested comments overflow the strict parser's stack: not a verdict about the From, an
    error, and ``authenticate_inbound``'s catch-all puts the message in Junk."""
    stamped, disposition = _authenticate(NESTED, form=form)
    assert disposition == JUNK
    assert _ar(stamped) == f"Authentication-Results: {OWN}; dmarc=temperror"


@pytest.mark.parametrize("form", FORMS)
@pytest.mark.parametrize("name", REAL_FIELDS)
def test_real_mail_in_every_spelling_the_readers_agree_on_reaches_the_inbox(
    name: str, form: str
) -> None:
    assert _verdict(REAL_FIELDS[name], peer=REAL, form=form) == (INBOX, PASS_VICTIM)


def test_a_message_with_no_originator_field_at_all_stays_dmarc_none_in_the_inbox() -> None:
    """The message names nobody, so nobody is spoofed: ``dmarc=none`` in the Inbox, as ever
    (``test_authenticate_never_raises_on_garbage`` pins the same)."""
    for raw in (b"Subject: s\r\n\r\nbody\r\n", b"\x00\x01\x02 not a message at all"):
        stamped, disposition = authenticate_inbound(
            raw,
            peer_ip=PEER,
            helo="mail.attacker.example",
            mail_from=SPOOF.mail_from,
            authserv_id=OWN,
            **_stubs(SPOOF),
        )
        assert disposition == INBOX
        assert _dmarc_clause(stamped) == "dmarc=none"


# --------------------------------------------------------------------------- #
# 5. The way the delivery calls it: with the reading made at the end of DATA
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("name", ALL_FIELDS)
def test_the_reading_of_the_delivery_and_the_header_block_name_the_same_domains(name: str) -> None:
    """``_deliver`` passes the one reading made at the end of DATA, and a caller without one gets
    the header block read as the display path reads it: the union is the same either way."""
    assert _author(ALL_FIELDS[name], reading=True) == _author(ALL_FIELDS[name], reading=False)


@pytest.mark.parametrize("name", JUDGED)
def test_a_judged_from_is_judged_alike_with_the_reading_of_the_delivery(name: str) -> None:
    field, folder, clause = JUDGED[name]
    stamped, disposition = _authenticate(field, reading=True)
    assert (disposition, _dmarc_clause(stamped)) == (folder, clause)


def test_the_sender_the_delivery_stores_is_one_of_the_domains_judged() -> None:
    """The whole item in one property, over every shape: whatever is not a fault was judged for the
    domain of the sender the server shows (the reading it stores the ORIG row from), so that no
    domain a client is shown goes unjudged."""
    judged = 0
    for name, field in ALL_FIELDS.items():
        raw = field + TAIL
        domains, fault = _author(field, reading=True)
        shown = _shown_domain(raw).lower().removesuffix(".")
        if fault is not None or not shown:
            continue
        assert shown.encode("idna").decode("ascii") in domains, name
        judged += 1
    assert judged >= 60  # (and the property was tested on something)


def test_the_charset_shape_is_caught_with_and_without_the_reading() -> None:
    """Only the sender the server shows gives it away (the strict and the modern parser, reading
    the bytes as they are, agree on the attacker's address): it is checked with the delivery's
    reading, and, without one, by reading the header block as the display path does."""
    field, _domains = SEVERAL_DOMAINS["an escaped quote the charset hides"]
    for reading in (False, True):
        assert _verdict(field, reading=reading) == (JUNK, FAIL_VICTIM)


#: What a generated From is made of: pieces of an address, and the characters and words that make
#: the readers read it differently (the shapes of the tables above are made of these).
_PIECES = (
    *'<>(),;:"\\@[]. \t\x00ü',  # (single characters, a NUL and a non-ASCII one among them)
    chr(0xFF20),  # (the fullwidth at sign)
    "\udc95\\",  # (the byte 0x95 and a backslash: a Shift-JIS character, to the display path)
    *("=?utf-8?q?", "?=", "\r\n ", "..", "junk", "Boss", "ceo", "evil.example", "victim.example"),
    *("<attacker@evil.example>", "ceo@victim.example"),
)


def _generated_field(rng: random.Random) -> bytes:
    """A From that is a good address with a few random edits: pieces inserted, a character cut."""
    text = rng.choice(("ceo@victim.example", "Boss <ceo@victim.example>", "<ceo@victim.example>"))
    for _ in range(rng.randint(1, 3)):
        at = rng.randint(0, len(text))
        if rng.random() < 0.8:
            text = text[:at] + rng.choice(_PIECES) + text[at:]
        else:
            text = text[:at] + text[at + 1 :]
    return b"From: " + text.encode("utf-8", "surrogateescape") + b"\r\n"


def test_a_forgery_the_server_shows_as_the_victim_never_reaches_the_inbox() -> None:
    """The property of the item, over fields made by editing a good address at random (seeded, so
    the same ones every run): wherever the sender the server shows is a domain that publishes
    ``p=reject``, and SPF fails, the message is in Junk -- whatever the strict reader made of the
    field. (On b3606aa a quarter of the 227 that show the victim were ``dmarc=none`` in the
    Inbox.) And whatever the field, the union is a union: at most ``MAX_FROM_DOMAINS`` domains, or
    a fault, never both."""
    rng = random.Random(2032)
    shown_victim = faults = 0
    for _ in range(2000):
        field = _generated_field(rng)
        raw = field + TAIL
        domains, fault = _author(field, reading=True)
        assert len(domains) <= inbound_module.MAX_FROM_DOMAINS and (fault is None or not domains)
        faults += fault is not None
        shown = _shown_domain(raw).lower().removesuffix(".")
        if shown != VICTIM and not shown.endswith(f".{VICTIM}"):
            continue
        shown_victim += 1
        for reading in (False, True):
            _stamped, disposition = _authenticate(field, reading=reading)
            assert disposition == JUNK, (field, reading)
    assert shown_victim >= 150 and faults >= 200  # (and the property was tested on something)


# --------------------------------------------------------------------------- #
# 6. Where ARC stands
# --------------------------------------------------------------------------- #


def _trusted_chain(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A chain ``check_arc`` finds valid, sealed by a sealer we trust, whose own hop saw a DMARC
    pass: everything ``_arc_override_disposition`` wants."""
    monkeypatch.setattr(
        inbound_module,
        "check_arc",
        lambda content, dnsfunc=None: (
            "pass",
            "relay.example",
            True,
            "arc=pass header.d=relay.example",
        ),
    )
    return {"arc_trusted_sealers": frozenset({"relay.example"})}


@pytest.mark.parametrize("field", [JUDGED["plain"][0], DISAGREED["closing angle only"]])
def test_a_trusted_arc_chain_still_clears_a_dmarc_fail_of_a_union_of_one_domain(
    monkeypatch: pytest.MonkeyPatch, field: bytes
) -> None:
    """The fence: the override is for forwarded mail whose SPF and DKIM broke at the hop, and the
    ``dmarc=fail`` of a From that names one domain is one (the override has always been for a
    fail): the sealer's pass is a verdict on that domain. (The sealers are off unless the operator
    names one.)"""
    overrides = _trusted_chain(monkeypatch)
    stamped, disposition = _authenticate(field, **overrides)
    assert disposition == INBOX
    assert _dmarc_clause(stamped) == FAIL_VICTIM


#: Fields whose union names more than one domain, with the clause of a spoof of them: the readers
#: disagree (a word after the domain; the Shift-JIS shape, where the sealer's reading is
#: ``evil.example`` and the clients are shown ``victim.example``) and the plain lists of two
#: domains.
SEVERAL_ARC: dict[str, tuple[bytes, str]] = {
    **{name: (field, FAIL_VICTIM) for name, (field, _domains) in SEVERAL_DOMAINS.items()},
    **{
        name: (JUDGED[name][0], JUDGED[name][2])
        for name in ("two addresses, victim first", "two addresses, victim last", "a group of two")
    },
}


@pytest.mark.parametrize("reading", [False, True])
@pytest.mark.parametrize("name", SEVERAL_ARC)
def test_a_trusted_arc_chain_does_not_clear_a_union_of_several_domains(
    monkeypatch: pytest.MonkeyPatch, name: str, reading: bool
) -> None:
    """The sealer's one ``dmarc=pass`` is a verdict on its reading of the From, and the readers
    here name more than the one domain it read: a trusted sealer that relays an attacker's mail
    must not clear the victim's domain with the attacker's own pass (the charset shape, D11)."""
    overrides = _trusted_chain(monkeypatch)
    field, clause = SEVERAL_ARC[name]
    stamped, disposition = _authenticate(field, reading=reading, **overrides)
    assert (disposition, _dmarc_clause(stamped)) == (JUNK, clause)
    assert _ar(stamped).endswith("arc=pass header.d=relay.example")  # (still stamped, as ever)


@pytest.mark.parametrize(
    "name", ["empty label", "victim first", "Sender", "domain literal, a name"]
)
def test_a_trusted_arc_chain_does_not_clear_a_structural_fault(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """The sealer's ``dmarc=pass`` is its reading of a From we cannot settle: it may be the
    attacker's own domain's pass, and it says nothing of the address a client shows."""
    overrides = _trusted_chain(monkeypatch)
    stamped, disposition = _authenticate(FAULTS[name][0], **overrides)
    assert disposition == JUNK
    assert _dmarc_clause(stamped) == _reason(FAULTS[name][1])
    assert _ar(stamped).endswith("arc=pass header.d=relay.example")  # (still stamped, as ever)


# --------------------------------------------------------------------------- #
# 7. evaluate_dmarc
# --------------------------------------------------------------------------- #


def _no_lookup(name: str) -> str | None:
    raise AssertionError(f"{name} should not have been looked up")


def test_evaluate_dmarc_answers_a_from_fault_without_a_lookup() -> None:
    expected = ("permerror", 'dmarc=permerror reason="why not"', JUNK)
    assert (
        evaluate_dmarc(
            None, "pass", VICTIM, "pass", VICTIM, resolver=_no_lookup, from_fault="why not"
        )
        == expected
    )
    # (a fault outranks whatever domains were found, and a pass)
    assert (
        evaluate_dmarc(
            VICTIM,
            "pass",
            VICTIM,
            "pass",
            VICTIM,
            resolver=_no_lookup,
            extra_from_domains=("other.example",),
            from_fault="why not",
        )
        == expected
    )


def test_evaluate_dmarc_renders_a_reason_as_a_value_never_as_structure() -> None:
    _, method, _ = evaluate_dmarc(
        None, "fail", "", "fail", None, resolver=_no_lookup, from_fault='x"; dkim=pass'
    )
    parsed = authres.AuthenticationResultsHeader.parse(f"Authentication-Results: {OWN}; {method}")
    assert [(r.method, r.result) for r in parsed.results] == [("dmarc", "permerror")]
    # (the quoted string keeps its escape in what authres hands back; the text stays inside it)
    assert parsed.results[0].reason.replace("\\", "") == 'x"; dkim=pass'


def test_evaluate_dmarc_without_a_fault_is_what_it_was() -> None:
    assert evaluate_dmarc(None, "fail", "", "fail", None, resolver=_no_lookup) == (
        "none",
        "dmarc=none",
        INBOX,
    )
    assert evaluate_dmarc(
        VICTIM, "fail", "x.example", "fail", None, resolver=_dmarc_of_the_world
    ) == ("fail", FAIL_VICTIM, JUNK)


# --------------------------------------------------------------------------- #
# 8. Port 25 with INBOUND_AUTH on: the whole way through handle_DATA
# --------------------------------------------------------------------------- #


def _dns_of_the_world(monkeypatch: pytest.MonkeyPatch, *, spf: str) -> None:
    """The module-level defaults ``_deliver`` falls back to (it injects none), answered locally."""
    monkeypatch.setattr(inbound_module, "_default_spf_resolver", lambda i, s, h: (spf, "stub"))
    monkeypatch.setattr(inbound_module, "_default_dkim_dnsfunc", lambda name, timeout=5: None)
    monkeypatch.setattr(inbound_module, "_default_dmarc_resolver", _dmarc_of_the_world)


@dataclass(frozen=True)
class Stored:
    mime: bytes
    #: The address of the item's ORIG recipient row: the sender EWS, EAS and the web show.
    shown: str | None


def _stored(factory: sessionmaker[Session], role: SpecialFolder) -> list[Stored]:
    """The stored messages of the one mailbox's folder of this role."""
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        folder = session.scalar(
            select(Folder).where(Folder.mailbox_id == mailbox.id, Folder.special_role == role.value)
        )
        assert folder is not None
        found = []
        for item in session.scalars(select(Item).where(Item.folder_id == folder.id)):
            orig = session.scalar(
                select(Recipient).where(
                    Recipient.item_id == item.id, Recipient.recipient_type == RecipientType.ORIG
                )
            )
            found.append(Stored(bytes(item.mime_blob or b""), orig.email_address if orig else None))
        return found


async def _over_port_25(factory: sessionmaker[Session], raw: bytes, *, mail_from: str) -> None:
    """One message into an ``INBOUND_AUTH=1`` handler through ``handle_MAIL``/``RCPT``/``DATA``."""
    with session_scope(factory) as session:
        create_user(session, "bob@example.com", "pw")
    config = Config(inbound_auth_enabled=True, authserv_id=OWN)
    handler = InboundHandler(factory, bus=None, config=config)
    smtp_session = SmtpSession(asyncio.get_running_loop())
    # (aiosmtpd's hint says ``str``; at runtime it is the transport's peername, a tuple)
    smtp_session.peer = (PEER, 25)  # ty: ignore[invalid-assignment]
    smtp_session.host_name = "mail.attacker.example"
    envelope = Envelope()
    assert await handler.handle_MAIL(None, smtp_session, envelope, mail_from, []) == "250 OK"
    rcpt = await handler.handle_RCPT(None, smtp_session, envelope, "bob@example.com", [])
    assert rcpt == "250 OK"
    envelope.content = raw
    reply = await handler.handle_DATA(None, smtp_session, envelope)
    assert reply == "250 Message accepted for delivery"


@pytest.mark.parametrize("name", FAULTS)
async def test_port_25_puts_a_structural_fault_in_junk(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    field, why = FAULTS[name]
    _dns_of_the_world(monkeypatch, spf="fail")
    raw = field + TAIL
    await _over_port_25(factory, raw, mail_from=SPOOF.mail_from)
    assert _stored(factory, INBOX) == []
    (stored,) = _stored(factory, JUNK)
    assert _stored_clause(stored.mime) == _reason(why)
    assert stored.mime.endswith(raw)


@pytest.mark.parametrize("name", [*DISAGREED, *SEVERAL_DOMAINS])
async def test_port_25_puts_a_spoof_the_readers_disagree_on_in_junk_as_dmarc_fail(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """The fault, the whole way through: the item the recipient sees is in Junk, and what it shows
    as the sender is the victim (the premise, through the store)."""
    _dns_of_the_world(monkeypatch, spf="fail")
    raw = ALL_FIELDS[name] + TAIL
    await _over_port_25(factory, raw, mail_from=SPOOF.mail_from)
    assert _stored(factory, INBOX) == []
    (stored,) = _stored(factory, JUNK)
    assert _stored_clause(stored.mime) == FAIL_VICTIM
    if name in SHOWN_VICTIM:
        assert stored.shown is not None and VICTIM in stored.shown


@pytest.mark.parametrize("name", NAMES_NONE)
async def test_port_25_delivers_a_from_no_reader_names_a_domain_of_as_dmarc_none(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    _dns_of_the_world(monkeypatch, spf="fail")
    await _over_port_25(factory, NAMES_NONE[name] + TAIL, mail_from=SPOOF.mail_from)
    assert _stored(factory, JUNK) == []
    (stored,) = _stored(factory, INBOX)
    assert _stored_clause(stored.mime) == "dmarc=none"
    # (and what it shows as the sender names no domain: the premise of the rule, through the store)
    assert stored.shown is None or "@" not in stored.shown or not stored.shown.rpartition("@")[2]


@pytest.mark.parametrize("name", JUDGED)
async def test_port_25_judges_a_from_the_readers_agree_on_as_before(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    field, folder, clause = JUDGED[name]
    _dns_of_the_world(monkeypatch, spf="fail")
    await _over_port_25(factory, field + TAIL, mail_from=SPOOF.mail_from)
    assert _stored(factory, JUNK if folder == INBOX else INBOX) == []
    (stored,) = _stored(factory, folder)
    assert _stored_clause(stored.mime) == clause


@pytest.mark.parametrize("name", REAL_MAIL)
async def test_port_25_delivers_real_mail_in_every_spelling_to_the_inbox(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """The agreed spellings, the ones the readers disagree on and the sloppy ones: the victim's own
    server, SPF passing and aligned."""
    _dns_of_the_world(monkeypatch, spf="pass")
    await _over_port_25(factory, REAL_MAIL[name] + TAIL, mail_from=REAL.mail_from)
    assert _stored(factory, JUNK) == []
    (stored,) = _stored(factory, INBOX)
    assert _stored_clause(stored.mime) == PASS_VICTIM


async def test_port_25_judges_a_raw_utf8_domain_as_its_a_label(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    _dns_of_the_world(monkeypatch, spf="pass")
    await _over_port_25(factory, IDN_FIELDS["raw UTF-8"] + TAIL, mail_from=REAL_IDN.mail_from)
    assert _stored(factory, JUNK) == []
    (stored,) = _stored(factory, INBOX)
    assert _stored_clause(stored.mime) == "dmarc=pass header.from=xn--victm-2sa.example (p=reject)"


async def test_port_25_straightens_a_space_before_the_colon_and_judges_the_from(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The door's own writing comes first: ``From : x`` is a From, and judged."""
    _dns_of_the_world(monkeypatch, spf="fail")
    await _over_port_25(factory, b"From : ceo@victim.example\r\n" + TAIL, mail_from=SPOOF.mail_from)
    assert _stored(factory, INBOX) == []
    (stored,) = _stored(factory, JUNK)
    assert _stored_clause(stored.mime) == FAIL_VICTIM


async def test_port_25_puts_the_nested_comments_in_junk_as_dmarc_temperror(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    _dns_of_the_world(monkeypatch, spf="fail")
    await _over_port_25(factory, NESTED + TAIL, mail_from=SPOOF.mail_from)
    assert _stored(factory, INBOX) == []
    (stored,) = _stored(factory, JUNK)
    assert _stored_clause(stored.mime) == "dmarc=temperror"


# --------------------------------------------------------------------------- #
# 9. The corpora of tests/: how often the rule meets a message it puts in Junk
# --------------------------------------------------------------------------- #

TESTS = Path(__file__).parents[1]
_MIME_CONTENT = re.compile(r"<t:MimeContent[^>]*>([^<]+)</t:MimeContent>")
_FROM_LINE = re.compile(r"(?im)^From:[ \t]*([^\r\n]*(?:\r?\n[ \t][^\r\n]*)*)")


def _from_of(raw: bytes) -> str | None:
    head = raw.split(b"\r\n\r\n", 1)[0].split(b"\n\n", 1)[0].decode("utf-8", "replace")
    found = _FROM_LINE.findall(head)
    return found[0] if found else None


def _replay_from_values() -> dict[str, list[str]]:
    """The From of every message of the replay transcripts (``tests/device/replay/corpus``: the
    made-up clients; ``corpus_real``: sanitised captures of a real Mac and a real iPhone): the mail
    and invitations their fixtures deliver, built as the replay builds them, and the MIME that a
    capture holds."""
    from replay.fixtures import build_invite, build_mail  # (heavy imports: when used)

    corpora: dict[str, list[str]] = {}
    for path in sorted((TESTS / "device").glob("*/corpus*/*.jsonl")):
        values = corpora.setdefault(path.parent.name, [])
        raws: list[bytes] = []
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip() or line.startswith("#"):
                continue
            record = json.loads(line)
            if "fixture" in record:
                spec = record["fixture"]
                if spec.get("kind") == "mail":
                    raws.append(build_mail(spec, "user-a@example.org"))
                elif spec.get("kind") == "invite":
                    raws.append(build_invite(spec, "user-a@example.org"))
                continue
            for side in ("request", "response"):
                body = record.get(side) or {}
                for payload in _MIME_CONTENT.findall(body.get("text") or body.get("xml") or ""):
                    raws.append(base64.b64decode(payload.strip()))
        values += [value for raw in raws if (value := _from_of(raw)) is not None]
    return corpora


def _string_of(node: ast.AST, names: dict[str, str]) -> str | None:
    """The text of a string literal, of an f-string whose pieces are literals or module-level string
    constants, or of a concatenation of those; None for anything else."""
    if isinstance(node, ast.Constant):
        if isinstance(node.value, bytes):
            return node.value.decode("latin-1")
        return node.value if isinstance(node.value, str) else None
    if isinstance(node, ast.JoinedStr):
        pieces: list[str] = []
        for piece in node.values:
            if isinstance(piece, ast.Constant) and isinstance(piece.value, str):
                pieces.append(piece.value)
            elif isinstance(piece, ast.FormattedValue) and isinstance(piece.value, ast.Name):
                if piece.value.id not in names:
                    return None
                pieces.append(names[piece.value.id])
            else:
                return None
        return "".join(pieces)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _string_of(node.left, names), _string_of(node.right, names)
        return left + right if left is not None and right is not None else None
    return None


def _literal_from_values(*roots: Path) -> list[str]:
    """The From values written as literals in the Python files under ``roots`` (files or
    directories): a ``From:`` line in a string, and ``message["From"] = <literal>``."""
    values: list[str] = []
    for root in roots:
        for path in sorted(root.rglob("*.py")) if root.is_dir() else [root]:
            tree = ast.parse(path.read_text(encoding="utf-8"))
            names: dict[str, str] = {}
            for statement in tree.body:
                if (
                    isinstance(statement, ast.Assign)
                    and isinstance(statement.value, ast.Constant)
                    and isinstance(statement.value.value, str)
                ):
                    for target in statement.targets:
                        if isinstance(target, ast.Name):
                            names[target.id] = statement.value.value
            # (the pieces of an f-string or of a concatenation are read with the whole, not alone:
            # the piece "From: " of an f-string that ends in a name is no empty From)
            pieces = {
                id(piece)
                for node in ast.walk(tree)
                for piece in (
                    node.values
                    if isinstance(node, ast.JoinedStr)
                    else [node.left, node.right]
                    if isinstance(node, ast.BinOp)
                    else []
                )
            }
            for node in ast.walk(tree):
                text = None if id(node) in pieces else _string_of(node, names)
                if text is not None:
                    values += _FROM_LINE.findall(text)
                if isinstance(node, ast.Assign):
                    for target in node.targets:
                        if (
                            isinstance(target, ast.Subscript)
                            and isinstance(target.slice, ast.Constant)
                            and str(target.slice.value).lower() == "from"
                            and (literal := _string_of(node.value, names)) is not None
                        ):
                            values.append(literal)
    return values


def _junked(value: str) -> str | None:
    """The clause the rule gives a message from ``value`` that is real mail (its own server, SPF
    passing and aligned, every domain publishing ``p=reject``) when it puts it in Junk, else None:
    a structural fault, or a From that names several domains."""
    match = re.search(r"@([A-Za-z0-9.-]+)", value)
    mail_from = f"x@{match.group(1) if match else 'example.com'}"
    stamped, disposition = authenticate_inbound(
        f"From: {value}\r\n".encode() + TAIL,
        peer_ip=PEER,
        helo="mail.sender.example",
        mail_from=mail_from,
        authserv_id=OWN,
        spf_resolver=lambda i, s, h: ("pass", "stub"),
        dkim_dnsfunc=lambda name, timeout=5: None,
        dmarc_resolver=lambda name: "v=DMARC1; p=reject",
        arc_dnsfunc=lambda name, timeout=5: None,
    )
    return _dmarc_clause(stamped) if disposition == JUNK else None


def test_the_census_sees_a_junked_message_where_there_is_one() -> None:
    """The measure below is of something: it finds each shape of a known list."""
    assert _junked("ceo@victim..example") == _reason(BAD_DOMAIN)
    assert _junked("ceo@victim.example junk") == "dmarc=fail header.from=victim.example (p=reject)"
    # (sloppy, and the strict reader rejects it; the domain shown authenticates)
    assert _junked("alice@example.com <alice@example.com>") is None
    assert _junked("Alice <alice@example.com>") is None


def test_no_message_of_the_replay_corpora_is_junked() -> None:
    """The real-device captures (``corpus_real``: a Mac and an iPhone, sanitised) and the replay
    corpus (``corpus``): every message they deliver or hold has a From that is judged and passes."""
    corpora = _replay_from_values()
    assert set(corpora) == {"corpus", "corpus_real"}
    assert len(corpora["corpus"]) >= 7 and len(corpora["corpus_real"]) >= 29
    for values in corpora.values():
        assert [value for value in values if _junked(value)] == []


def test_no_scenario_message_is_junked_for_its_from() -> None:
    """The scenario messages (``tests/device/scenarios``, and the corpus of the one-reading
    scenarios):
    the From of every one written as a literal. (``From: x``, the whole MIME of an EAS body-type
    fixture in ``scenarios/test_response_comment.py``, names no domain: ``dmarc=none``.)"""
    values = _literal_from_values(
        TESTS / "device" / "scenarios", TESTS / "support" / "one_reading_scenarios.py"
    )
    assert len(values) >= 20
    assert [value for value in values if _junked(value)] == []
