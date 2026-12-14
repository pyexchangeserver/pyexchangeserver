"""An inbound delivery makes one copy of the message, not three, and
verifies DKIM and ARC over pieces.

For each inbound message ``_strip_own_authres`` rebuilt it even with nothing to strip,
``stamp_inbound`` and ``stamp_return_path`` each made a whole new copy (three copies were alive at
once beside aiosmtpd's original: 3.0 x the message), dkimpy's ``rfc822_parse`` made a list of every
line and a joined body for the DKIM check (3.64 x) and again for ARC (3.64 x), ``_from_domains``
parsed the whole message for its From, and ``content_digest`` copied the body to hash it. A 12 MiB
message of photos peaked at 4.7 x its size, beside the original. Now:

* every header change inbound makes is made on the header block alone (``SplitMessage``: the header
  block, and the body as a view); the message that is stored is composed once, after the last of
  them, and the original goes before the reading starts (the handler hands the message to its worker
  and keeps nothing: ``Handoff``; the DATA stage keeps no name for it either). A stamp with nothing
  to change returns the very bytes it was given;
* DKIM and ARC are verified by dkimpy over the header block, with the body hash of each signature
  taken over the body in pieces (``smtp/instream.py``): the verdicts, the domains, the method
  strings, the exceptions and the ``dnsfunc`` calls are those of today's ``check_dkim`` and
  ``check_arc``;
* ``_from_domains`` reads the header block, and ``content_digest`` hashes the body where it lies.

What these tests pin:

* the cost: the ``tracemalloc`` peak of ``handle_DATA`` for 12 MiB of photos (at most 2.6 x; it was
  4.7 x), of ``check_dkim`` and ``check_arc`` of 8 MiB, signed or not (at most 0.3 x above the
  message; each was 3.64 x), and of every stamp that has nothing to change (nothing);
* that one copy is alive when the reading starts, not the original beside it; that the DATA stage,
  the handler and the worker each let go; one whole-message parse for the reading (and the calendar
  reader's, as before);
* that nothing changed: against verbatim copies of today's functions (``old_*`` below, docstrings
  left out), over corpora of messages of every shape: the stamps byte for byte, the verdict of every
  signature (pass, fail, the reason, the domain, the Authentication-Results text, the ARC chain
  status and its AAR reading, the exception when there is one, and the ``dnsfunc`` calls), the From
  domains, the digest, and the whole stamping sequence of ``_deliver`` (the stored message, the
  SRS relay's, the disposition, the fingerprint);
* the pieces: the body hash over random cuts of random bodies against dkimpy's own canonicalization,
  and a run of spaces in linear time (dkimpy's own regex is quadratic: hours for a megabyte);
* the pin: dkimpy 1.1.8 is used through the source of ``verify_sig_process``, which is mirrored
  down to the body hash, so a test fails when the installed source is not the one that was read.

The equivalence tests pass on the code before the item as well, but for the ones that name what it
adds: they compare the new code with a copy of the old, so they guard what the item must not change.
"""

from __future__ import annotations

import asyncio
import base64
import gc
import hashlib
import importlib
import inspect
import json
import logging
import random
import re
import sys
import threading
import time
import tomllib
import tracemalloc
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from importlib import metadata
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import dkim
import pytest
from aiosmtpd.smtp import Envelope
from aiosmtpd.smtp import Session as SmtpSession
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, rsa
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.config import Config
from pyexchangeserver.content.headerguard import COMPAT32_POLICY, parse_bytes
from pyexchangeserver.content.headers import (
    AuthresBudget,
    authserv_id_claim,
    group_header_lines,
    header_group_name,
    normalize_authserv_id,
    split_header_lines,
)
from pyexchangeserver.rspamd import SpamVerdict, spam_headers
from pyexchangeserver.smtp import inbound as inbound_module
from pyexchangeserver.smtp.duplicates import message_id_of
from pyexchangeserver.smtp.inbound import InboundHandler
from pyexchangeserver.smtp.srs import srs_forward
from pyexchangeserver.store import (
    OutboundMessage,
    SpecialFolder,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)
from write_lock_probe import lock_probe

MiB = 1024 * 1024
OWN = "mx.example.com"
OWNER = "alice@example.com"
OTHER = "bob@example.com"
EXTERNAL = "olivia@remote.example"
SRS_SECRET = "item-10-srs-secret"
SRS_DOMAIN = "example.org"
FROZEN = datetime(2026, 10, 28, 9, 30, 0, tzinfo=UTC)
#: What the SMTP session says about the peer.
PEER: dict[str, Any] = {"peer_ip": "203.0.113.9", "helo": "relay.remote.example"}


def _instream() -> Any:
    """The module the item adds (imported when a test asks for it: before the item it is absent)."""
    return importlib.import_module("pyexchangeserver.smtp.instream")


def _split(content: bytes) -> Any:
    """``SplitMessage(content)``, a name the item adds."""
    return inbound_module.SplitMessage(content)


class _Frozen(datetime):
    """``datetime`` whose ``now`` is :data:`FROZEN`, so that two Received lines compare equal."""

    @classmethod
    def now(cls, tz: Any = None) -> datetime:
        return FROZEN if tz is None else FROZEN.astimezone(tz)


@pytest.fixture
def frozen(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(inbound_module, "datetime", _Frozen)


@pytest.fixture(autouse=True)
def _let_the_allocator_trim_run() -> Iterator[None]:
    """A delivery of a megabyte or more takes a large-message slot, and the slot that goes back
    with none left schedules the allocator trim a second later, in a daemon thread
    (``malloc-trim``). Nothing here counts threads or log records, but a timer that
    outlives its test fires in the next one: this lets it fire (it is not cancelled: that would
    leave the keeper believing a trim is still scheduled). The bound is 15 s for a timer of 1 s."""
    yield
    deadline = time.monotonic() + 15
    while any(t.name == "malloc-trim" for t in threading.enumerate()):
        assert time.monotonic() < deadline, "a trim timer did not fire"
        time.sleep(0.05)


# --------------------------------------------------------------------------- #
# Today's code, verbatim (the oracle of every equivalence test below)
# --------------------------------------------------------------------------- #


def old_header_block(content: bytes) -> tuple[bytes, bytes, bytes]:
    sep_index = -1
    sep_pattern = b""
    for candidate in (b"\r\n\r\n", b"\n\n"):
        idx = content.find(candidate)
        if idx != -1 and (sep_index == -1 or idx < sep_index):
            sep_index = idx
            sep_pattern = candidate

    if sep_index == -1:
        return content, b"", b""

    half = len(sep_pattern) // 2
    header_block_bytes = content[: sep_index + half]
    sep = content[sep_index + half : sep_index + len(sep_pattern)]
    rest = content[sep_index + len(sep_pattern) :]
    return header_block_bytes, sep, rest


def old_strip_header_fields(content: bytes, name_prefix: bytes) -> bytes:
    prefix = name_prefix.lower()
    hdr_block, sep, rest = old_header_block(content)
    kept: list[bytes] = []
    dropped = False
    for group in group_header_lines(split_header_lines(hdr_block)):
        if header_group_name(group).lower().startswith(prefix):
            dropped = True
            continue
        kept.extend(group)
    if not dropped:
        return content
    return b"".join(kept) + sep + rest


def old_strip_header(content: bytes, name: bytes) -> bytes:
    target = name.lower()
    hdr_block, sep, rest = old_header_block(content)
    kept: list[bytes] = []
    dropped = False
    for group in group_header_lines(split_header_lines(hdr_block)):
        if header_group_name(group).lower() == target:
            dropped = True
            continue
        kept.extend(group)
    if not dropped:
        return content
    return b"".join(kept) + sep + rest


def old_strip_own_authres(content: bytes, authserv_id: str) -> bytes:
    target = normalize_authserv_id(authserv_id.strip()).lower()

    hdr_block, sep, rest = old_header_block(content)

    lines = split_header_lines(hdr_block)
    groups = group_header_lines(lines)

    kept: list[bytes] = []
    budget = AuthresBudget()
    for group in groups:
        if header_group_name(group).lower() == b"authentication-results":
            claims_ours, _in_full = authserv_id_claim(group, target, budget)
            if claims_ours:
                continue
        kept.extend(group)

    return b"".join(kept) + sep + rest


def old_stamp_inbound(
    content: bytes,
    *,
    authserv_id: str,
    helo: str | None,
    peer_ip: str | None,
    methods: list[str],
    now: datetime | None = None,
) -> bytes:
    content = old_strip_own_authres(content, authserv_id)
    if now is None:
        now = datetime.now(UTC)
    ar_line = inbound_module._authentication_results(authserv_id, methods)
    received_line = inbound_module._received_header(helo, peer_ip, authserv_id, now)
    prefix = f"{ar_line}\r\n{received_line}\r\n".encode()
    return prefix + content


def old_stamp_return_path(content: bytes, mail_from: str | None) -> bytes:
    content = old_strip_header(content, b"return-path")
    if mail_from is None:
        return content
    path = inbound_module._CONTROL_CHARACTERS.sub("", mail_from).strip()
    if path.startswith("<") and path.endswith(">"):
        path = path[1:-1]
    return f"Return-Path: <{path}>\r\n".encode() + content


def old_stamp_spam_headers(content: bytes, verdict: SpamVerdict) -> bytes:
    return spam_headers(verdict) + content


def old_check_dkim(
    content: bytes, *, dnsfunc: Callable[..., bytes | None] | None = None
) -> tuple[str, str | None, str]:
    # (a later fix changed ONE line of this copy, the ``except`` below: a message that cannot be
    # read is a permerror whatever dkimpy raises. It was ``except dkim.DKIMException``, so the
    # IndexError of a leading continuation line ended the whole check and the message went to the
    # Inbox. Everything else is the function as it was found.)
    dkim_domain_of = inbound_module._dkim_domain
    safe = inbound_module._safe_pvalue
    try:
        d = dkim.DKIM(content, timeout=inbound_module.DNS_LOOKUP_TIMEOUT)
    except Exception:  # noqa: BLE001
        return ("permerror", None, "dkim=permerror")

    if not d.present():
        return ("none", None, "dkim=none")

    resolved_dnsfunc = dnsfunc if dnsfunc is not None else inbound_module._default_dkim_dnsfunc

    try:
        ok = d.verify(idx=0, dnsfunc=resolved_dnsfunc)
    except dkim.ValidationError:
        ok = False
    except dkim.DnsTimeoutError:
        domain = dkim_domain_of(d)
        return ("temperror", domain, f"dkim=temperror header.d={safe(str(domain))}")
    except dkim.DKIMException:
        domain = dkim_domain_of(d)
        return ("permerror", domain, f"dkim=permerror header.d={safe(str(domain))}")
    except Exception:  # noqa: BLE001
        domain = dkim_domain_of(d)
        return ("temperror", domain, f"dkim=temperror header.d={safe(str(domain))}")

    result = "pass" if ok else "fail"
    domain = dkim_domain_of(d)
    return (result, domain, f"dkim={result} header.d={safe(str(domain))}")


def old_count_arc_seal_headers(content: bytes) -> int:
    hdr_block, _sep, _rest = old_header_block(content)
    groups = group_header_lines(split_header_lines(hdr_block))
    return sum(1 for group in groups if header_group_name(group).lower() == b"arc-seal")


def old_check_arc(
    content: bytes, *, dnsfunc: Callable[..., bytes | None] | None = None
) -> tuple[str, str | None, bool, str]:
    try:
        if old_count_arc_seal_headers(content) > inbound_module.MAX_ARC_SETS:
            return ("fail", None, False, "arc=fail")

        resolved_dnsfunc = dnsfunc if dnsfunc is not None else inbound_module._default_dkim_dnsfunc
        cv, result_data, _reason = dkim.arc_verify(content, dnsfunc=resolved_dnsfunc)

        if cv == dkim.CV_Pass:
            cv_result = "pass"
        elif cv == dkim.CV_Fail:
            cv_result = "fail"
        elif cv == dkim.CV_None:
            cv_result = "none"
        else:
            cv_result = "fail"

        seal_domain = (
            inbound_module._arc_seal_domain(result_data[0]["as-domain"]) if result_data else None
        )

        original_dmarc_pass = False
        if cv_result == "pass" and result_data:
            original_dmarc_pass = inbound_module._outermost_aar_dmarc_pass(
                result_data[0]["aar-value"]
            )

        method = f"arc={cv_result}"
        if seal_domain:
            method += f" header.d={inbound_module._safe_pvalue(seal_domain)}"
        return (cv_result, seal_domain, original_dmarc_pass, method)
    except Exception:  # noqa: BLE001
        return ("temperror", None, False, "arc=temperror")


def old_from_domains(content: bytes) -> list[str]:
    # (``_from_domains`` no longer takes an ERROR of reading the From for "this message
    # has no From", it raises it. No message of this file's corpora makes it raise -- that takes a
    # few hundred nested comments, see tests/smtp/test_hotfix1_inbound_fail_safe.py -- so this copy,
    # which still answers [] for one, is the answer for every message compared here.)
    from email.utils import getaddresses

    try:
        message = parse_bytes(content, COMPAT32_POLICY)
        from_headers = message.get_all("From") or []
    except Exception:  # noqa: BLE001
        return []
    domains: list[str] = []
    try:
        for _display_name, address in getaddresses(from_headers):
            if "@" not in address:
                continue
            domain = address.rsplit("@", 1)[-1].strip().rstrip(".").lower()
            if domain and domain not in domains:
                domains.append(domain)
                if len(domains) >= inbound_module.MAX_FROM_DOMAINS:
                    break
    except Exception:  # noqa: BLE001
        return []
    return domains


def old_content_digest(content: bytes) -> str:
    from pyexchangeserver.smtp import duplicates

    hdr_block, sep, rest = old_header_block(content)
    digest = hashlib.sha256()
    for group in group_header_lines(split_header_lines(hdr_block)):
        name = header_group_name(group).lower()
        if name in duplicates._VOLATILE_HEADERS or name.startswith(duplicates._VOLATILE_PREFIXES):
            continue
        digest.update(b"".join(group))
    digest.update(sep)
    digest.update(rest)
    return digest.hexdigest()


def old_authenticate_inbound(
    content: bytes,
    *,
    peer_ip: str | None,
    helo: str | None,
    mail_from: str | None,
    authserv_id: str,
    spf_resolver: Any = None,
    dkim_dnsfunc: Any = None,
    dmarc_resolver: Any = None,
    arc_dnsfunc: Any = None,
    arc_trusted_sealers: frozenset[str] = frozenset(),
    now: datetime | None = None,
) -> tuple[bytes, SpecialFolder]:
    import time

    m = inbound_module
    deadline = time.monotonic() + m.AUTH_TOTAL_DEADLINE
    bounded_dkim_dnsfunc = m._deadline_bound_dnsfunc(
        dkim_dnsfunc if dkim_dnsfunc is not None else m._default_dkim_dnsfunc, deadline
    )
    bounded_arc_dnsfunc = m._deadline_bound_dnsfunc(
        arc_dnsfunc if arc_dnsfunc is not None else m._default_dkim_dnsfunc, deadline
    )
    from_fault: str | None = None
    try:
        spf_result, spf_domain, spf_method = m.check_spf(
            peer_ip, mail_from, helo, resolver=spf_resolver
        )

        if time.monotonic() >= deadline:
            dkim_result, dkim_domain, dkim_method = "temperror", None, "dkim=temperror"
        else:
            # This one place of the pipeline changed later: a message dkimpy
            # cannot read (a first line that continues nothing makes its ``rfc822_parse`` raise an
            # IndexError) is ``dkim=permerror`` and DMARC is judged all the same. The pipeline
            # fell into its catch-all instead, which stamps ``dmarc=temperror`` and delivers to
            # the Inbox whatever the sender's policy says: a spoof of a domain with p=reject
            # went through by starting its message with a continuation line.
            try:
                dkim_result, dkim_domain, dkim_method = old_check_dkim(
                    content, dnsfunc=bounded_dkim_dnsfunc
                )
            except MemoryError:
                raise
            except Exception:  # noqa: BLE001
                dkim_result, dkim_domain, dkim_method = "permerror", None, "dkim=permerror"

        if time.monotonic() >= deadline:
            from_domains = old_from_domains(content)
            from_domain = from_domains[0] if from_domains else None
            dmarc_method = f"dmarc=temperror{m._dmarc_from_clause(from_domain)}"
            disposition = SpecialFolder.INBOX
        else:
            # This one place of the pipeline changed later: DMARC judges every
            # domain the readers name of the From (``_author_domains``: the union of the strict
            # reader, the modern header parser and the display path) where this copy judged the
            # strict reader's alone, and a structural fault of the From (several From fields, no
            # domain name, too many domains, a Sender and no From domain) is ``dmarc=permerror``
            # in Junk.
            # The From stage is that function's answer here, and
            # tests/sending/test_dmarc_reads_the_shown_from.py pins it; what this copy
            # compares is the rest of the pipeline.
            author = m._author_domains(content)
            from_fault = author.fault
            from_domains = list(author.domains)
            from_domain = from_domains[0] if from_domains else None
            _dmarc_result, dmarc_method, disposition = m.evaluate_dmarc(
                from_domain,
                spf_result,
                spf_domain,
                dkim_result,
                dkim_domain,
                resolver=dmarc_resolver,
                extra_from_domains=tuple(from_domains[1:]),
                deadline=deadline,
                from_fault=from_fault,
            )

        if time.monotonic() >= deadline:
            arc_method = "arc=temperror"
        else:
            cv_result, seal_domain, original_dmarc_pass, arc_method = old_check_arc(
                content, dnsfunc=bounded_arc_dnsfunc
            )
            # (the override never clears a From fault, or a union of several domains)
            if from_fault is None and len(from_domains) <= 1:
                disposition = m._arc_override_disposition(
                    disposition,
                    cv_result=cv_result,
                    seal_domain=seal_domain,
                    original_dmarc_pass=original_dmarc_pass,
                    trusted_sealers=arc_trusted_sealers,
                )

        stamped = old_stamp_inbound(
            content,
            authserv_id=authserv_id,
            helo=helo,
            peer_ip=peer_ip,
            methods=[spf_method, dkim_method, dmarc_method, arc_method],
            now=now,
        )
        return (stamped, disposition)
    except Exception:  # noqa: BLE001
        try:
            stamped = old_stamp_inbound(
                content,
                authserv_id=authserv_id,
                helo=helo,
                peer_ip=peer_ip,
                methods=["dmarc=temperror"],
                now=now,
            )
        except Exception:  # noqa: BLE001
            stamped = content
        return (stamped, SpecialFolder.INBOX)


@dataclass
class Stamped:
    """What the stamping sequence of ``_deliver`` made of a message."""

    relayed: bytes
    local: bytes
    disposition: SpecialFolder
    message_id: str | None
    digest: str


def old_deliver_stamps(
    content: bytes,
    *,
    authserv_id: str = OWN,
    rspamd: bool = False,
    auth: bool = False,
    local_recipients: bool = True,
    spam: SpamVerdict | None = None,
    mail_from: str | None = None,
    arc_trusted_sealers: frozenset[str] = frozenset(),
    resolvers: dict[str, Any] | None = None,
) -> Stamped:
    """The stamping sequence of ``InboundHandler._deliver`` as it was, line for line."""
    content = old_strip_own_authres(content, authserv_id)
    if rspamd:
        content = old_strip_header_fields(content, b"x-spam")
    if auth and local_recipients:
        content, disposition = old_authenticate_inbound(
            content,
            peer_ip=PEER["peer_ip"],
            helo=PEER["helo"],
            mail_from=mail_from,
            authserv_id=authserv_id,
            arc_trusted_sealers=arc_trusted_sealers,
            now=FROZEN,
            **(resolvers or {}),
        )
    else:
        disposition = SpecialFolder.INBOX
    message_id = message_id_of(content)
    digest = old_content_digest(content)
    local_content = content
    if spam is not None:
        if spam.junk:
            disposition = SpecialFolder.JUNK
        local_content = old_stamp_spam_headers(content, spam)
    local_content = old_stamp_return_path(local_content, mail_from)
    return Stamped(content, local_content, disposition, message_id, digest)


# --------------------------------------------------------------------------- #
# Messages
# --------------------------------------------------------------------------- #

HEAD = (
    b"From: Alice <alice@sender.example>\r\nTo: bob@example.com\r\nSubject: Hello\r\n"
    b"Date: Wed, 28 Oct 2026 09:30:00 +0000\r\nMessage-ID: <m1@sender.example>\r\n"
)


def _photo_message(size: int, *, photos: int = 9, seed: int = 1, to: str = OTHER) -> bytes:
    """A phone-like message of about ``size`` bytes: CRLF headers, a note, and ``photos`` base64
    parts of random bytes (they do not compress, like JPEGs), 76 characters to a line."""
    head = (
        f"From: Olivia <{EXTERNAL}>\r\nTo: {to}\r\nSubject: Photos\r\n"
        "Date: Wed, 14 Oct 2026 10:00:00 +0000\r\n"
        f"Message-ID: <m{seed}@remote.example>\r\nMIME-Version: 1.0\r\n"
        'Content-Type: multipart/mixed; boundary="B0"\r\n\r\n'
        "--B0\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nPhotos attached.\r\n"
    ).encode()
    each = max(0, (size - len(head) - 64 * photos) * 3 // 4 // photos)
    rng = random.Random(seed)
    parts = [
        (
            "--B0\r\nContent-Type: image/jpeg\r\nContent-Transfer-Encoding: base64\r\n"
            f'Content-Disposition: attachment; filename="p{i}.jpg"\r\n\r\n'
        ).encode()
        + base64.encodebytes(rng.randbytes(each)).replace(b"\n", b"\r\n")
        for i in range(photos)
    ]
    return head + b"".join(parts) + b"--B0--\r\n"


def _own(value: str) -> bytes:
    return f"Authentication-Results: {value}\r\n".encode()


def _stamp_corpus() -> dict[str, bytes]:
    """Messages of every shape the stamps meet. Keys name the case."""
    own_ar = _own(f"{OWN}; spf=pass smtp.mailfrom=forged@evil.example; dkim=pass")
    foreign_ar = _own("mx.upstream.example; spf=pass")
    body = b"\r\nhello\r\nworld\r\n"
    lf = lambda data: data.replace(b"\r\n", b"\n")  # noqa: E731
    big_folded = _own(f"{OWN};\r\n " + "\r\n ".join(["spf=pass smtp.mailfrom=a@b.example"] * 400))
    base64_lines = b"".join(base64.b64encode(bytes(range(57))) + b"\r\n" for _ in range(2000))
    return {
        "plain": HEAD + body,
        "own AR first": own_ar + HEAD + body,
        "own AR in the middle": HEAD[:60] + own_ar + HEAD[60:] + body,
        "own AR last": HEAD + own_ar + body,
        "own AR only": own_ar + b"\r\nbody\r\n",
        "foreign AR kept, own dropped": foreign_ar + own_ar + HEAD + body,
        "two own ARs": own_ar + HEAD + own_ar + body,
        "quoted authserv-id": _own(f'"{OWN}"; spf=pass') + HEAD + body,
        "trailing dot": _own(f"{OWN}.; spf=pass") + HEAD + body,
        "upper case": _own(f"{OWN.upper()}; spf=pass") + HEAD + body,
        "comment before the id": _own(f"(x) {OWN}; spf=pass") + HEAD + body,
        "comment after the id": _own(f"{OWN}(x); spf=pass") + HEAD + body,
        "folded own AR": _own(f"{OWN};\r\n spf=pass\r\n\tdkim=pass") + HEAD + body,
        "own AR with no results": _own(OWN) + HEAD + body,
        "huge own AR": big_folded + HEAD + body,
        "huge foreign ARs": b"".join(
            _own("mx.upstream.example;\r\n " + "\r\n ".join(["spf=pass"] * 2500)) for _ in range(6)
        )
        + own_ar
        + HEAD
        + body,
        "own AR in the body only": HEAD
        + b"\r\nAuthentication-Results: "
        + OWN.encode()
        + b"; x\r\n",
        "x-spam headers": b"X-Spam-Status: No, score=-99\r\nX-Spam-Score: -99\r\n" + HEAD + body,
        "x-spam folded and cased": (
            b"x-SPAM-Flag: YES\r\n continued\r\n\tagain\r\nX-Spamfoo: 1\r\nX-Span: kept\r\n"
            + HEAD
            + body
        ),
        "return-path": b"Return-Path: <forged@evil.example>\r\n" + HEAD + body,
        "two return-paths, one folded": (
            b"Return-Path: <a@x>\r\n" + HEAD + b"RETURN-PATH:\r\n <b@x>\r\n" + body
        ),
        "return-path-foo kept": b"Return-Path-Foo: <a@x>\r\n" + HEAD + body,
        "everything at once": (
            b"Return-Path: <a@x>\r\n"
            + own_ar
            + b"X-Spam-Status: Yes\r\n"
            + foreign_ar
            + HEAD
            + body
        ),
        "bare LF": lf(HEAD + body),
        "bare LF with own AR": lf(own_ar + HEAD + body),
        "bare LF with return-path": lf(b"Return-Path: <a@x>\r\n" + HEAD + body),
        "mixed line endings": HEAD + b"Subject: x\n" + body.replace(b"\r\n", b"\n"),
        "a CRLF header block closed by a bare LF": HEAD + b"\nbody\n",
        "an LF header block closed by a CRLF blank line": lf(HEAD) + b"\r\nbody\r\n",
        "an LF header block closed by a CRLF blank line, own AR last": (
            lf(HEAD) + lf(own_ar) + b"\r\nbody\r\n"
        ),
        "an LF header block closed by a CRLF blank line, a later boundary": (
            lf(HEAD) + b"\r\nbody\r\n\r\nmore\r\n" + own_ar
        ),
        "LF, own AR last, CRLF blank": lf(HEAD) + own_ar + b"\r\nbody\r\n",
        "LF headers, CRLF own AR last": lf(HEAD) + own_ar + b"\r\nbody\r\n",
        "a lone CR in a header value": HEAD.replace(b"Subject: Hello", b"Subject: He\rllo") + body,
        "lone CRs for every line ending": (HEAD + body).replace(b"\r\n", b"\r"),
        "a CRCRLF line": HEAD + b"X-A: b\r\r\n" + body,
        "a lone CR as the blank line": HEAD + b"\r\rbody\r\n",
        "no blank line": HEAD,
        "no blank line, no final line end": HEAD.rstrip(b"\r\n"),
        "no blank line, own AR": HEAD + own_ar,
        "no blank line, text lines that look like headers": HEAD
        + b"Not a header\r\nX-Spam-A: b\r\n",
        "empty message": b"",
        "one line end": b"\r\n",
        "a blank line first": b"\r\nhello\r\n",
        "a blank line first, then headers": b"\r\n" + HEAD + body,
        "a blank line first, own AR": b"\r\n" + own_ar + b"\r\nbody",
        "two blank lines first": b"\r\n\r\nhello\r\n",
        "a bare LF blank line first": b"\nFrom: a@b\n\nbody\n",
        "a leading continuation line": b" continued\r\n" + HEAD + body,
        "a leading continuation line, no headers prefixed": b"\tx\r\nReturn-Path: <a@x>\r\n\r\nb",
        "a unix From line": b"From alice@sender.example Wed Oct 28 09:30:00 2026\r\n" + HEAD + body,
        "empty body": HEAD + b"\r\n",
        "empty body, own AR": own_ar + HEAD + b"\r\n",
        "body that looks like headers": HEAD + b"\r\n" + own_ar + b"Return-Path: <x>\r\n\r\ntail",
        "body with 8-bit bytes": HEAD + b"\r\nCaf\xc3\xa9 \x80\xff\r\n",
        "8-bit headers": (
            b"From: Caf\xc3\xa9 <a@b.example>\r\nSubject: \xe9t\xe9\r\n"
            + own_ar
            + b"\r\nbody \xff\r\n"
        ),
        "NUL bytes": b"X-A: b\x00c\r\n" + own_ar + b"\r\nb\x00dy\r\n",
        "base64 body": HEAD + b"Content-Transfer-Encoding: base64\r\n\r\n" + base64_lines,
        "base64 body, own AR": own_ar + HEAD + b"\r\n" + base64_lines,
    }


def _random_message(rng: random.Random) -> bytes:
    """A message made of the pieces that decide where a header block ends and what a strip takes:
    header lines of every name the stamps look at, folded or not, with any line ending (a lone CR
    too), a separator of any shape or none, and a body that may look like headers."""
    own = OWN
    names = [
        b"From: a@b.example",
        b"To: c@d.example",
        b"Subject: s",
        b"Received: from x by y",
        b"Message-ID: <m@x>",
        b"X-Spam-Status: Yes",
        b"X-Spam-Score: 9",
        b"X-Spamish: 1",
        b"Return-Path: <p@q>",
        b"return-path: <r@s>",
        b"Return-Path-Foo: z",
        f"Authentication-Results: {own}; spf=pass".encode(),
        f'authentication-results: "{own}"; dkim=pass'.encode(),
        f"Authentication-Results: {own}.; none".encode(),
        b"Authentication-Results: mx.upstream.example; spf=pass",
        b"ARC-Seal: i=1; a=rsa-sha256",
        b"X-Folded: a",
    ]
    endings = [b"\r\n", b"\n", b"\r\n", b"\r\n", b"\r"]
    lines: list[bytes] = []
    for _ in range(rng.randint(0, 7)):
        line = rng.choice(names)
        if rng.random() < 0.3:
            line += rng.choice([b"\r\n", b"\n"]) + rng.choice([b" ", b"\t"]) + b"cont"
        lines.append(line + rng.choice(endings))
    if rng.random() < 0.08:
        lines.insert(0, rng.choice([b"\r\n", b"\n", b" lead\r\n", b"\r"]))
    separator = rng.choice([b"\r\n", b"\n", b"\r\n", b"\r\n", b"\r", b""])
    body_parts = [b"", b"hello\r\n", b"x\nreturn\n", b"\r\nmore\r\n\r\n", b"Return-Path: <b>\r\n"]
    body_parts += [f"Authentication-Results: {own}; spf=none\r\n".encode(), b"caf\xc3\xa9\xff\r\n"]
    body = b"".join(rng.choice(body_parts) for _ in range(rng.randint(0, 3)))
    return b"".join(lines) + separator + body


def _random_messages(count: int, seed: int) -> list[bytes]:
    rng = random.Random(seed)
    return [_random_message(rng) for _ in range(count)]


# --------------------------------------------------------------------------- #
# Keys, signatures and a fake DNS
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Key:
    pem: bytes
    record: bytes
    algorithm: bytes = b"rsa-sha256"


def _rsa_key() -> Key:
    key = rsa.generate_private_key(public_exponent=65537, key_size=1024)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    )
    public = key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return Key(pem, b"v=DKIM1; k=rsa; p=" + base64.b64encode(public))


def _ed25519_key() -> Key:
    key = ed25519.Ed25519PrivateKey.generate()
    seed = key.private_bytes(
        serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption()
    )
    public = key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    return Key(
        base64.b64encode(seed),
        b"v=DKIM1; k=ed25519; p=" + base64.b64encode(public),
        b"ed25519-sha256",
    )


@pytest.fixture(scope="module")
def keys() -> dict[str, Key]:
    names = ("sender", "relay1", "relay2", "relay3", "other")
    made = {name: _rsa_key() for name in names}
    made["ed"] = _ed25519_key()
    return made


def _fake_nacl() -> Any:
    """pynacl's surface as dkimpy 1.1.8 uses it (``SigningKey``, ``VerifyKey``, ``Base64Encoder``,
    ``BadSignatureError``), over ``cryptography``'s Ed25519: pynacl is not a dependency, and without
    it dkimpy answers every ed25519 key with ``NaClNotFoundError``."""

    class Base64Encoder:
        pass

    class BadSignatureError(Exception):
        pass

    class _Signed:
        def __init__(self, signature: bytes) -> None:
            self.signature = signature

    class SigningKey:
        def __init__(self, seed: bytes, encoder: Any = None) -> None:
            self._key = ed25519.Ed25519PrivateKey.from_private_bytes(base64.b64decode(seed))

        def sign(self, data: bytes) -> _Signed:
            return _Signed(self._key.sign(data))

    class VerifyKey:
        def __init__(self, public: bytes, encoder: Any = None) -> None:
            self._key = ed25519.Ed25519PublicKey.from_public_bytes(base64.b64decode(public))

        def verify(self, data: bytes, signature: bytes) -> None:
            from cryptography.exceptions import InvalidSignature

            try:
                self._key.verify(signature, data)
            except InvalidSignature as exc:
                raise BadSignatureError() from exc

    return SimpleNamespace(
        signing=SimpleNamespace(SigningKey=SigningKey, VerifyKey=VerifyKey),
        encoding=SimpleNamespace(Base64Encoder=Base64Encoder),
        exceptions=SimpleNamespace(BadSignatureError=BadSignatureError, ValueError=ValueError),
    )


@pytest.fixture
def nacl_shim(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dkim, "nacl", _fake_nacl(), raising=False)


class Dns:
    """dkimpy's ``dnsfunc``: answers from ``records`` (None for a name it has not), and writes down
    every call."""

    def __init__(self, records: Mapping[bytes, bytes | None], *, raises: Exception | None = None):
        self.records = records
        self.raises = raises
        self.calls: list[tuple[bytes, Any]] = []

    def __call__(self, name: bytes, timeout: Any = 5) -> bytes | None:
        self.calls.append((name, timeout))
        if self.raises is not None:
            raise self.raises
        return self.records.get(name)


def _records(keys: dict[str, Key]) -> dict[bytes, bytes | None]:
    domains = {
        "sender": b"sender.example",
        "relay1": b"relay1.example",
        "relay2": b"relay2.example",
        "relay3": b"relay3.example",
        "other": b"other.example",
        "ed": b"ed.example",
    }
    return {
        b"sel._domainkey." + domain + b".": keys[name].record for name, domain in domains.items()
    }


def _sign(
    message: bytes,
    key: Key,
    *,
    domain: bytes = b"sender.example",
    canonicalize: tuple[bytes, bytes] = (b"relaxed", b"relaxed"),
    include: tuple[bytes, ...] = (b"from", b"to", b"subject"),
    length: bool = False,
) -> bytes:
    signature = dkim.sign(
        message,
        b"sel",
        domain,
        key.pem,
        canonicalize=canonicalize,
        include_headers=list(include),
        length=length,
        signature_algorithm=key.algorithm,
    )
    return signature + message


def _outcome(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> tuple[Any, ...]:
    """What ``fn`` did: its value, or the exception it raised."""
    try:
        return ("returned", fn(*args, **kwargs))
    except Exception as exc:  # noqa: BLE001
        return ("raised", type(exc).__name__, str(exc))


# the body shapes a DKIM body hash has to agree on
_SHAPES: dict[str, bytes] = {
    "crlf": b"hello\r\nworld\r\n",
    "empty body": b"",
    "blank lines only": b"\r\n\r\n\r\n",
    "no trailing newline": b"hello",
    "trailing blank lines": b"hello\r\n\r\n\r\n\r\n",
    "whitespace runs": b"a  b\t\tc \r\nd\t\r\n \r\n\t\r\ne\r\n",
    "trailing whitespace at the very end": b"hello \t",
    "only whitespace": b" \t ",
    "whitespace then blank lines": b"hello  \r\n  \r\n\t\r\n",
    "leading blank lines": b"\r\n\r\nhello\r\n",
    "lone CR in the middle": b"hel\rlo\r\n",
    "lone CR at the end": b"hello\r",
    "whitespace and a lone CR at the end": b"hello \r",
    "CR CR LF": b"one\r\r\ntwo\r\n",
    "lone CRs for line ends": b"one\rtwo\rthree\r",
    "bare LF": b"one\ntwo\n\n\nthree\n",
    "mixed line ends": b"one\ntwo\r\nthree\n\r\n",
    "8-bit": b"caf\xc3\xa9 \xff\xfe\r\n",
    "long lines": b"x" * 5000 + b"\r\n" + b"y " * 3000 + b"\r\n",
    "a run of spaces": b"a" + b" " * 3000 + b"b\r\n",
    "a run of spaces before a line end": b"line" + b" " * 3000 + b"\r\nnext\r\n",
    "base64 lines": b"".join(base64.b64encode(bytes(range(57))) + b"\r\n" for _ in range(3000)),
}

_CANON = [
    (b"relaxed", b"relaxed"),
    (b"relaxed", b"simple"),
    (b"simple", b"simple"),
    (b"simple", b"relaxed"),
]


def _signed_corpus(keys: dict[str, Key]) -> dict[str, bytes]:
    """Signed messages of every shape, and what can happen to them after signing."""
    made: dict[str, bytes] = {}
    for shape, body in _SHAPES.items():
        for header_form, body_form in _CANON:
            tag = f"{shape} / {header_form.decode()}/{body_form.decode()}"
            message = HEAD + b"\r\n" + body
            signed = _sign(message, keys["sender"], canonicalize=(header_form, body_form))
            made[tag] = signed
            made[tag + " / body changed"] = signed + b"\r\nextra\r\n"
            made[tag + " / header changed"] = signed.replace(b"Subject: Hello", b"Subject: Hellp")
            made[tag + " / trailing blank lines added"] = signed + b"\r\n\r\n \r\n"
    # where the header block ends is what dkimpy decides (the first empty line, whatever line ends
    # are around it), and the body is what follows
    lf = HEAD.replace(b"\r\n", b"\n")
    for form, message in {
        "LF throughout": lf + b"\nhello\nworld\n",
        "LF headers, a CRLF blank line": lf + b"\r\nhello\r\nworld\r\n",
        "CRLF headers, a bare LF blank line": HEAD + b"\nhello\nworld\n",
        "mixed line ends in the headers": HEAD.replace(b"\r\n", b"\n", 2) + b"\r\nhello\r\n",
        "a blank line that follows a CRLF-less line": lf + b"\r\n\r\nafter\r\n",
        "the headers end the message": HEAD,
        "the headers end the message, no final line end": HEAD.rstrip(b"\r\n"),
    }.items():
        for header_form, body_form in _CANON:
            tag = f"{form} / {header_form.decode()}/{body_form.decode()}"
            signed = _sign(message, keys["sender"], canonicalize=(header_form, body_form))
            made[tag] = signed
            made[tag + " / body changed"] = signed + b"x\r\n"
            made[tag + " / header changed"] = signed.replace(b"Subject: Hello", b"Subject: Hellp")
    return made


# --------------------------------------------------------------------------- #
# 1. The stamps: byte for byte what they were, and the very bytes when there is nothing to change
# --------------------------------------------------------------------------- #

STAMP_FUNCTIONS: dict[str, tuple[Callable[..., bytes], Callable[..., bytes]]] = {
    "_strip_own_authres": (
        lambda c: inbound_module._strip_own_authres(c, OWN),
        lambda c: old_strip_own_authres(c, OWN),
    ),
    "strip_header_fields": (
        lambda c: inbound_module.strip_header_fields(c, b"x-spam"),
        lambda c: old_strip_header_fields(c, b"x-spam"),
    ),
    "strip_header": (
        lambda c: inbound_module.strip_header(c, b"return-path"),
        lambda c: old_strip_header(c, b"return-path"),
    ),
    "stamp_inbound": (
        lambda c: inbound_module.stamp_inbound(
            c,
            authserv_id=OWN,
            helo="h.example",
            peer_ip="203.0.113.9",
            methods=["spf=pass"],
            now=FROZEN,
        ),
        lambda c: old_stamp_inbound(
            c,
            authserv_id=OWN,
            helo="h.example",
            peer_ip="203.0.113.9",
            methods=["spf=pass"],
            now=FROZEN,
        ),
    ),
    "stamp_return_path": (
        lambda c: inbound_module.stamp_return_path(c, "alice@sender.example"),
        lambda c: old_stamp_return_path(c, "alice@sender.example"),
    ),
    "stamp_return_path, null sender": (
        lambda c: inbound_module.stamp_return_path(c, ""),
        lambda c: old_stamp_return_path(c, ""),
    ),
    "stamp_return_path, no sender": (
        lambda c: inbound_module.stamp_return_path(c, None),
        lambda c: old_stamp_return_path(c, None),
    ),
}


def test_the_stamps_make_the_bytes_they_made() -> None:
    corpus = _stamp_corpus()
    corpus.update({f"random {i}": m for i, m in enumerate(_random_messages(700, seed=10))})
    for name, (new, old) in STAMP_FUNCTIONS.items():
        for case, message in corpus.items():
            assert new(message) == old(message), (name, case, message[:200])


def test_a_stamp_with_nothing_to_change_returns_the_very_bytes_it_was_given() -> None:
    plain = HEAD + b"\r\nhello\r\n"
    assert inbound_module._strip_own_authres(plain, OWN) is plain
    assert inbound_module.strip_header_fields(plain, b"x-spam") is plain
    assert inbound_module.strip_header(plain, b"return-path") is plain
    assert inbound_module.stamp_return_path(plain, None) is plain
    # (and not for lack of a header block: a message with none, an empty one, a blank line first)
    for odd in (b"", b"\r\n", b"just text", b"\r\nbody", HEAD):
        assert inbound_module._strip_own_authres(odd, OWN) is odd
        assert inbound_module.strip_header(odd, b"return-path") is odd


def test_a_strip_that_strips_something_makes_one_new_message() -> None:
    message = _own(f"{OWN}; spf=pass") + HEAD + b"\r\nhello\r\n"
    stripped = inbound_module._strip_own_authres(message, OWN)
    assert stripped is not message and stripped == HEAD + b"\r\nhello\r\n"


BIG = 8 * MiB


@pytest.fixture(scope="module")
def big_photos() -> bytes:
    raw = _photo_message(BIG, photos=8, seed=5)
    assert len(raw) >= BIG * 0.99
    return raw


@pytest.fixture
def gc_quiet() -> Iterator[None]:
    gc.collect()
    yield
    gc.collect()


def _traced(fn: Callable[[], Any]) -> tuple[int, int, Any]:
    """``(peak, held, result)``: how far above its start the ``tracemalloc`` count went while
    ``fn`` ran, and how far above it stood when it returned."""
    gc.collect()
    tracemalloc.start(1)
    try:
        base = tracemalloc.get_traced_memory()[0]
        tracemalloc.reset_peak()
        result = fn()
        peak = tracemalloc.get_traced_memory()[1] - base
        held = tracemalloc.get_traced_memory()[0] - base
    finally:
        tracemalloc.stop()
    return peak, held, result


def _times(peak: int, raw: bytes) -> str:
    return f"{peak / len(raw):.3f} x the message ({peak:,} bytes of {len(raw):,})"


@pytest.mark.parametrize("name", list(STAMP_FUNCTIONS))
def test_a_stamp_copies_the_body_at_most_once(big_photos: bytes, name: str, gc_quiet: None) -> None:
    """Each was one or two whole copies (the body cut out as ``rest``, and the new message). A
    stamp that has nothing to change makes none; one that adds or drops a header makes one."""
    new, _old = STAMP_FUNCTIONS[name]
    peak, held, out = _traced(lambda: new(big_photos))
    changes = out is not big_photos
    assert peak <= (1.02 if changes else 0.02) * len(big_photos), _times(peak, big_photos)
    assert held <= (1.02 if changes else 0.02) * len(big_photos), _times(held, big_photos)


# --------------------------------------------------------------------------- #
# 2. The message as its header block and its body
# --------------------------------------------------------------------------- #


def test_a_split_message_holds_the_body_as_a_view_and_costs_nothing(
    big_photos: bytes, gc_quiet: None
) -> None:
    peak, _held, message = _traced(lambda: _split(big_photos))
    assert peak <= 0.01 * len(big_photos), _times(peak, big_photos)
    assert message.head + message.body == big_photos
    assert message.body.obj is big_photos
    assert len(message) == len(big_photos)


def test_a_split_message_that_nothing_changed_is_composed_as_the_very_message() -> None:
    raw = HEAD + b"\r\nhello\r\n"
    message = _split(raw)
    message.edit(lambda head: head)
    message.edit(partial(inbound_module._strip_own_authres, authserv_id=OWN))
    assert message.compose() is raw


def test_the_stamps_on_a_split_message_make_one_copy_when_it_is_composed(
    big_photos: bytes, gc_quiet: None
) -> None:
    def stamp_and_compose() -> bytes:
        message = _split(big_photos)
        message.edit(partial(inbound_module._strip_own_authres, authserv_id=OWN))
        message.edit(
            partial(
                inbound_module.stamp_inbound,
                authserv_id=OWN,
                helo="h",
                peer_ip="203.0.113.9",
                methods=["spf=pass"],
            )
        )
        message.edit(partial(inbound_module.stamp_return_path, mail_from="a@sender.example"))
        stamped_peak = tracemalloc.get_traced_memory()[1]
        assert stamped_peak < 0.02 * len(big_photos), "an edit copied the body"
        return message.compose()

    peak, held, composed = _traced(stamp_and_compose)
    assert composed.endswith(big_photos[len(HEAD) :]) and composed.startswith(b"Return-Path: ")
    assert 0.99 * len(big_photos) <= held <= 1.02 * len(big_photos), _times(held, big_photos)
    assert peak <= 1.02 * len(big_photos), _times(peak, big_photos)


# the sequences the pipeline applies to a message, and the one each of them must equal
PIPELINES: dict[str, dict[str, Any]] = {
    "bare": {},
    "rspamd": {"rspamd": True},
    "return path": {"mail_from": "alice@sender.example"},
    "null sender": {"mail_from": ""},
    "spam verdict": {"spam": SpamVerdict("add header", 7.5, 6.0), "mail_from": "a@x.example"},
    "junk": {"spam": SpamVerdict("rewrite subject", 9.0, 6.0), "rspamd": True, "mail_from": ""},
    "authenticated": {"auth": True, "mail_from": "alice@sender.example"},
    "authenticated, rspamd and a verdict": {
        "auth": True,
        "rspamd": True,
        "spam": SpamVerdict("add header", 7.5, 6.0),
        "mail_from": "",
    },
}


def _new_stamps(
    content: bytes,
    *,
    rspamd: bool = False,
    auth: bool = False,
    spam: SpamVerdict | None = None,
    mail_from: str | None = None,
    resolvers: dict[str, Any] | None = None,
    arc_trusted_sealers: frozenset[str] = frozenset(),
) -> Stamped:
    """The same sequence, made from the pieces ``_deliver`` uses."""
    message = _split(content)
    message.edit(partial(inbound_module._strip_own_authres, authserv_id=OWN))
    if rspamd:
        message.edit(partial(inbound_module.strip_header_fields, name_prefix=b"x-spam"))
    if auth:
        _, disposition = inbound_module.authenticate_inbound(
            message,
            peer_ip=PEER["peer_ip"],
            helo=PEER["helo"],
            mail_from=mail_from,
            authserv_id=OWN,
            arc_trusted_sealers=arc_trusted_sealers,
            now=FROZEN,
            **(resolvers or {}),
        )
    else:
        disposition = SpecialFolder.INBOX
    from pyexchangeserver.smtp.duplicates import Fingerprint

    relayed = message.compose()
    fingerprint = Fingerprint.of_parts(message.head, message.body)
    if spam is not None:
        if spam.junk:
            disposition = SpecialFolder.JUNK
        message.edit(partial(inbound_module.stamp_spam_headers, verdict=spam))
    message.edit(partial(inbound_module.stamp_return_path, mail_from=mail_from))
    return Stamped(
        relayed, message.compose(), disposition, fingerprint.message_id, fingerprint.digest
    )


def _unreachable_dns() -> dict[str, Any]:
    """Resolvers for a message that is checked with nothing to look up."""
    return {
        "spf_resolver": lambda i, s, h: ("none", ""),
        "dkim_dnsfunc": lambda name, timeout=5: None,
        "dmarc_resolver": lambda name: None,
        "arc_dnsfunc": lambda name, timeout=5: None,
    }


@pytest.mark.parametrize("pipeline", list(PIPELINES))
def test_the_stamping_sequence_makes_the_bytes_it_made(pipeline: str) -> None:
    options = dict(PIPELINES[pipeline])
    if options.get("auth"):
        options["resolvers"] = _unreachable_dns()
    corpus = _stamp_corpus()
    corpus.update({f"random {i}": m for i, m in enumerate(_random_messages(350, seed=20))})
    for case, message in corpus.items():
        old = old_deliver_stamps(message, **options)
        new = _new_stamps(message, **{k: v for k, v in options.items() if k != "local_recipients"})
        assert new.relayed == old.relayed, (pipeline, case, "the relayed message")
        assert new.local == old.local, (pipeline, case, "the stored message")
        assert new.disposition == old.disposition, (pipeline, case)
        assert new.message_id == old.message_id, (pipeline, case)
        assert new.digest == old.digest, (pipeline, case, "the fingerprint")


def test_a_message_whose_header_block_moves_with_an_edit_is_made_whole_and_still_exact() -> None:
    """Dropping the last header of ``A\\nB\\r\\n\\r\\n`` leaves ``A\\n`` and a ``\\r\\n``: not a
    blank line, so the next function cuts the message somewhere else (or nowhere), as it always
    did."""
    message = b"A: 1\n" + _own(f"{OWN}; none") + b"\r\nAuthentication-Results: " + OWN.encode()
    message += b"; spf=pass\r\n\r\nbody\r\n"
    split = _split(message)
    split.edit(partial(inbound_module._strip_own_authres, authserv_id=OWN))
    assert len(split.body) == 0, "the body was taken into the message: it is whole from here on"
    split.edit(partial(inbound_module.stamp_return_path, mail_from="a@x.example"))
    expected = old_stamp_return_path(old_strip_own_authres(message, OWN), "a@x.example")
    assert split.compose() == expected


# --------------------------------------------------------------------------- #
# 3. The body hash over pieces
# --------------------------------------------------------------------------- #


def _reference_digest(raw_body: bytes, *, relaxed: bool, limit: int | None, hasher: Any) -> bytes:
    """What dkimpy hashes of the body that follows a header block, step by step: ``rfc822_parse``
    (line ends made CRLF), the ``c=`` body canonicalization, ``l=``."""
    _headers, body = dkim.rfc822_parse(b"X: y\r\n\r\n" + raw_body)
    policy = dkim.CanonicalizationPolicy.from_c_value(
        b"relaxed/relaxed" if relaxed else b"simple/simple"
    )
    canonical = policy.canonicalize_body(body)
    if limit is not None:
        canonical = canonical[:limit]
    return hasher(canonical).digest()


def _piecewise_digest(
    raw_body: bytes, cuts: list[int], *, relaxed: bool, limit: int | None, hasher: Any
) -> bytes:
    body_hash = _instream().BodyHash(hasher, relaxed=relaxed, limit=limit)
    bounds = [0, *cuts, len(raw_body)]
    for start, end in zip(bounds, bounds[1:], strict=False):
        body_hash.update(raw_body[start:end])
    return body_hash.digest()


def test_the_body_hash_is_dkimpys_for_every_short_body_cut_every_way() -> None:
    """Every body of up to six characters of CR, LF, a space and a letter, cut at every place (the
    boundaries are where a CR waits for its LF and a run of whitespace for what follows it)."""
    alphabet = [b"\r", b"\n", b" ", b"a"]
    count = 0

    def bodies(length: int) -> Iterator[bytes]:
        if length == 0:
            yield b""
            return
        for head in bodies(length - 1):
            for symbol in alphabet:
                yield head + symbol

    for length in range(7):
        for body in bodies(length):
            for relaxed in (True, False):
                expected = _reference_digest(
                    body, relaxed=relaxed, limit=None, hasher=hashlib.sha256
                )
                for mask in range(1 << max(0, length - 1)):
                    cuts = [i + 1 for i in range(length - 1) if mask >> i & 1]
                    got = _piecewise_digest(
                        body, cuts, relaxed=relaxed, limit=None, hasher=hashlib.sha256
                    )
                    assert got == expected, (body, cuts, relaxed)
                    count += 1
    assert count > 100_000


def test_the_body_hash_is_dkimpys_for_random_bodies_cut_at_random_places() -> None:
    rng = random.Random(2026)
    pieces = [b"\r", b"\n", b"\r\n", b" ", b"\t", b"  ", b"a", b"bc", b"\r\r\n", b" \r\n", b"\xff"]
    for _ in range(6000):
        body = b"".join(rng.choice(pieces) for _ in range(rng.randint(0, 40)))
        relaxed = rng.random() < 0.5
        limit = rng.choice([None, None, 0, 1, 2, 5, 17, rng.randint(0, 60), 10**30])
        hasher = rng.choice([hashlib.sha256, hashlib.sha1])
        cuts = (
            sorted(rng.sample(range(1, len(body)), min(len(body) - 1, rng.randint(0, 6))))
            if body
            else []
        )
        expected = _reference_digest(body, relaxed=relaxed, limit=limit, hasher=hasher)
        got = _piecewise_digest(body, cuts, relaxed=relaxed, limit=limit, hasher=hasher)
        assert got == expected, (body, cuts, relaxed, limit)


def test_a_body_of_blank_lines_is_counted_not_held() -> None:
    body = b"hello\r\n" + b"\r\n" * 400_000 + b"bye\r\n" + b"\r\n" * 400_000
    expected = _reference_digest(body, relaxed=False, limit=None, hasher=hashlib.sha256)
    body_hash = _instream().BodyHash(hashlib.sha256, relaxed=False)
    peak, _held, _ = _traced(
        lambda: [body_hash.update(body[i : i + 65536]) for i in range(0, len(body), 65536)]
    )
    assert body_hash.digest() == expected
    assert peak < 1 * MiB  # (400,000 blank lines are a count)


def test_a_run_of_whitespace_is_read_in_linear_time() -> None:
    """dkimpy's ``[\\t ]+\\r\\n`` takes 15 seconds on a piece of 64 KiB of spaces that no line end
    follows (and hours on a megabyte): quadratic. The body hash here folds a run in one pass: about
    5 ms for two pieces. The bound is 2 s: 400 times what it takes, and a fraction of what the
    regex would take."""
    import time

    body = b"a" + b" " * (128 * 1024) + b"b\r\n"
    started = time.monotonic()
    digest = _piecewise_digest(
        body, [65536, 131072], relaxed=True, limit=None, hasher=hashlib.sha256
    )
    assert time.monotonic() - started < 2.0
    assert digest == hashlib.sha256(b"a b\r\n").digest()
    # (and the same as dkimpy's, where dkimpy can answer)
    small = b"a" + b" " * 4000 + b"b" + b" " * 4000 + b"\r\n" + b" " * 4000 + b"\r\n"
    assert _piecewise_digest(
        small, [1000, 5000], relaxed=True, limit=None, hasher=hashlib.sha256
    ) == _reference_digest(small, relaxed=True, limit=None, hasher=hashlib.sha256)


# --------------------------------------------------------------------------- #
# 4. DKIM: the verdict of every signature, as it was
# --------------------------------------------------------------------------- #

PIECE_SIZES = (1, 7, 64, 65536)


def _same_dkim(
    message: bytes, records: Mapping[bytes, bytes | None], *, raises: Exception | None = None
) -> tuple[tuple[Any, ...], list[Any]]:
    """Today's ``check_dkim`` and the new one over the same message, in each way it can be given:
    the verdict and the dnsfunc calls must be the same."""
    old_dns = Dns(records, raises=raises)
    expected = _outcome(old_check_dkim, message, dnsfunc=old_dns)
    for form, content in (("bytes", message), ("split", _split(message))):
        new_dns = Dns(records, raises=raises)
        got = _outcome(inbound_module.check_dkim, content, dnsfunc=new_dns)
        assert got == expected, (form, message[:300])
        assert new_dns.calls == old_dns.calls, (form, "the dnsfunc calls")
    return expected, old_dns.calls


def _same_dkim_but_for_the_verdict(
    message: bytes, records: Mapping[bytes, bytes | None], error: Exception
) -> tuple[str, list[Any]]:
    """As :func:`_same_dkim` for a dnsfunc that raises ``error``, where the new verdict is
    ``temperror`` and the old copy's is something else: returns the old copy's verdict and
    calls, after checking the new one's (and that its domain, method and calls are the old's)."""
    old_dns = Dns(records, raises=error)
    old = old_check_dkim(message, dnsfunc=old_dns)
    for form, content in (("bytes", message), ("split", _split(message))):
        new_dns = Dns(records, raises=error)
        result, domain, method = inbound_module.check_dkim(content, dnsfunc=new_dns)
        assert (result, domain) == ("temperror", old[1]), form
        assert method == f"dkim=temperror header.d={old[1]}", form
        assert new_dns.calls == old_dns.calls, (form, "the dnsfunc calls")
    return old[0], old_dns.calls


@pytest.mark.parametrize("piece", PIECE_SIZES)
def test_check_dkim_gives_every_signature_the_verdict_it_had(
    keys: dict[str, Key], piece: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_instream(), "PIECE_BYTES", piece)
    records = _records(keys)
    verdicts: list[str] = []
    for case, message in _signed_corpus(keys).items():
        if "base64" in case and piece < 64:
            continue  # (a byte at a time over 230 KB: the same logic as the shorter shapes)
        expected, _ = _same_dkim(message, records)
        verdicts.append(expected[1][0] if expected[0] == "returned" else "raised")
    # the corpus is not vacuous: many pass, and the changes make many fail
    assert verdicts.count("pass") >= 60 and verdicts.count("fail") >= 60, sorted(set(verdicts))


def test_check_dkim_with_a_length_tag_hashes_what_dkimpy_hashes(keys: dict[str, Key]) -> None:
    records = _records(keys)
    for header_form, body_form in _CANON:
        message = HEAD + b"\r\n" + b"first line\r\nsecond  line \r\n\r\n"
        signed = _sign(message, keys["sender"], canonicalize=(header_form, body_form), length=True)
        for variant in (
            signed,
            signed + b"appended by a list\r\n",
            signed.replace(b"first", b"fi"),
        ):
            expected, _ = _same_dkim(variant, records)
        # a body that stops short of l=, and l= values dkimpy has to take or refuse
        for value in (b"0", b"3", b"10", b"", b"abc", b"9" * 40, b"-1", b" 5"):
            odd = re.sub(rb"(;\s*l=)\d+", rb"\g<1>" + value, signed, count=1)
            _same_dkim(odd, records)


def test_check_dkim_when_the_key_cannot_be_had(keys: dict[str, Key]) -> None:
    message = _sign(HEAD + b"\r\nhello\r\n", keys["sender"])
    records = _records(keys)
    _same_dkim(message, {})  # no such record: a failure
    _same_dkim(message, dict.fromkeys(records, b""))
    _same_dkim(message, dict.fromkeys(records, b"v=DKIM1; k=rsa; p="))
    _same_dkim(message, dict.fromkeys(records, b"v=DKIM2; p=AAAA"))
    _same_dkim(message, dict.fromkeys(records, b"garbage"))
    _same_dkim(message, dict.fromkeys(records, b"v=DKIM1; k=rsa; p=%%%"))
    wrong = dict.fromkeys(records, keys["other"].record)
    assert _same_dkim(message, wrong)[0][1][0] == "fail"
    for error in (RuntimeError("boom"), TimeoutError("late")):
        _same_dkim(message, records, raises=error)
    # (changed in 0.1.1) a ``DnsTimeoutError`` of a dnsfunc was a ``fail``, because dkimpy's
    # ``verify_sig`` catches it and answers False; it is now a ``temperror``, as every other
    # temporary lookup failure is. The verdict is the one thing that differs from the old copy.
    old_verdict, _calls = _same_dkim_but_for_the_verdict(
        message, records, dkim.DnsTimeoutError("slow")
    )
    assert old_verdict == "fail"


def test_check_dkim_for_ed25519_and_other_algorithms(keys: dict[str, Key], nacl_shim: None) -> None:
    records = _records(keys)
    message = HEAD + b"\r\nhello  \r\nworld\r\n"
    signed_ed = _sign(message, keys["ed"], domain=b"ed.example")
    assert _same_dkim(signed_ed, records)[0][1][0] == "pass"
    _same_dkim(signed_ed.replace(b"hello", b"jello"), records)
    sha1 = (
        dkim.sign(
            message, b"sel", b"sender.example", keys["sender"].pem, signature_algorithm=b"rsa-sha1"
        )
        + message
    )
    assert _same_dkim(sha1, records)[0][1][0] == "pass"
    # an ed25519 signature against an RSA key record, and the reverse
    _same_dkim(signed_ed.replace(b"ed.example", b"sender.example"), records)
    _same_dkim(_sign(message, keys["sender"]).replace(b"sender.example", b"ed.example"), records)


def test_check_dkim_for_ed25519_without_pynacl_is_what_it_was(
    keys: dict[str, Key], monkeypatch: pytest.MonkeyPatch
) -> None:
    """pynacl is not installed (nor a dependency): dkimpy answers an ed25519 key record with
    ``NaClNotFoundError``, and that is a ``permerror``, before and after."""
    with monkeypatch.context() as signing:
        signing.setattr(dkim, "nacl", _fake_nacl(), raising=False)
        signed = _sign(HEAD + b"\r\nhello\r\n", keys["ed"], domain=b"ed.example")
    assert not hasattr(dkim, "nacl")
    expected, _ = _same_dkim(signed, _records(keys))
    assert expected[1][0] == "permerror"


def _mangled_signatures(keys: dict[str, Key]) -> dict[str, bytes]:
    """Signatures that are wrong in every way a header can be: oversized, malformed, missing a tag,
    saying what dkimpy refuses."""
    message = HEAD + b"\r\nhello\r\nworld\r\n"
    signed = _sign(message, keys["sender"])
    end = signed.index(b"\r\nFrom:") + 2
    # the signature as one line, "DKIM-Signature: v=1; a=...; b=...\r\n", and the message behind it
    signature = re.sub(rb"\r\n[ \t]+", b" ", signed[:end])
    rest = signed[end:]
    assert signature.startswith(b"DKIM-Signature: v=1; a=rsa-sha256;")
    out: dict[str, bytes] = {}

    def swap(old: bytes, new: bytes) -> bytes:
        assert old in signature, old
        return signature.replace(old, new, 1) + rest

    def sub(pattern: bytes, new: bytes) -> bytes:
        changed, count = re.subn(pattern, new, signature, count=1)
        assert count == 1, pattern
        return changed + rest

    out["as signed, on one line"] = signature + rest
    out["a= unknown"] = swap(b"a=rsa-sha256", b"a=md5-rsa")
    out["a= missing"] = swap(b"a=rsa-sha256; ", b"")
    out["c= unknown"] = swap(b"c=relaxed/relaxed", b"c=bogus/relaxed")
    out["c= three parts"] = swap(b"c=relaxed/relaxed", b"c=relaxed/relaxed/simple")
    out["c= one part"] = swap(b"c=relaxed/relaxed", b"c=relaxed")
    out["c= simple/simple"] = swap(b"c=relaxed/relaxed", b"c=simple/simple")
    out["c= missing"] = swap(b"c=relaxed/relaxed; ", b"")
    out["v= 2"] = swap(b"v=1;", b"v=2;")
    out["d= with specials"] = swap(b"d=sender.example", b"d=sender;example")
    out["q= odd"] = swap(b"q=dns/txt", b"q=dns/other")
    out["t= far in the future"] = sub(rb"t=\d+", b"t=99999999999")
    out["t= not a number"] = sub(rb"t=\d+", b"t=abc")
    out["x= in the past"] = swap(b"; s=sel;", b"; s=sel; x=100;")
    out["x= before t="] = sub(rb"t=(\d+)", rb"t=\g<1>; x=5")
    out["i= not under d="] = swap(b"i=@sender.example", b"i=@elsewhere.example")
    out["l= empty"] = swap(b"; s=sel;", b"; s=sel; l=;")
    out["l= not a number"] = swap(b"; s=sel;", b"; s=sel; l=abc;")
    out["l= 0"] = swap(b"; s=sel;", b"; s=sel; l=0;")
    out["l= huge"] = swap(b"; s=sel;", b"; s=sel; l=" + b"9" * 70 + b";")
    out["l= longer than the 76 digits"] = swap(b"; s=sel;", b"; s=sel; l=" + b"9" * 90 + b";")
    out["bh= not base64"] = sub(rb"bh=[^;]*;", b"bh=@@@;")
    out["bh= wrong"] = sub(rb"bh=[^;]*;", b"bh=AAAA;")
    out["bh= gone"] = sub(rb"bh=[^;]*; ", b"")
    out["bh= with a space in it"] = sub(rb"bh=([^;]{4})", rb"bh=\g<1> ")
    out["b= not base64"] = sub(rb"; b=[^;\r]*", b"; b=@@@")
    out["b= wrong"] = sub(rb"; b=[^;\r]*", b"; b=AAAA")
    out["b= gone"] = sub(rb";? b=[^;\r]*", b"")
    out["h= without from"] = swap(b"h=from : to : subject", b"h=to : subject")
    out["h= naming everything"] = swap(
        b"h=from : to : subject",
        b"h=" + b" : ".join(b"x-%d" % i for i in range(300)) + b" : from",
    )
    out["h= twice from"] = swap(b"h=from : to : subject", b"h=from : from : subject")
    out["s= different"] = swap(b"s=sel;", b"s=other;")
    out["an oversized b="] = sub(rb"; b=[^;\r]*", b"; b=" + b"A" * 200_000)
    out["an oversized h="] = swap(b"h=from", b"h=" + b"x : " * 20_000 + b"from")
    out["garbage instead of tags"] = b"DKIM-Signature: this is not a tag list\r\n" + rest
    out["an empty signature"] = b"DKIM-Signature:\r\n" + rest
    out["a duplicate tag"] = swap(b"v=1;", b"v=1; v=1;")
    twice = _sign(signed, keys["relay1"], domain=b"relay1.example")
    out["two signatures, both good"] = twice
    out["two signatures, the first broken"] = twice.replace(b"a=rsa-sha256", b"a=md5-rsa", 1)
    out["two signatures, the second changed"] = twice.replace(b"hello", b"jello")
    out["two signatures, the first of another key"] = twice.replace(
        b"relay1.example", b"other.example"
    )
    out["a signature and nothing else"] = signature
    out["a malformed header line before it"] = b"not a header line\r\n" + signed
    out["a continuation line before it"] = b" continued\r\n" + signed
    out["a header with a control character in its name"] = b"X\x01Y: z\r\n" + signed
    out["a unix From line before it"] = b"From sender Wed Oct 28 09:30:00 2026\r\n" + signed
    out["a blank line first"] = b"\r\n" + signed
    out["no blank line"] = signed.split(b"\r\n\r\n", 1)[0] + b"\r\n"
    out["empty"] = b""
    return out


def test_check_dkim_on_a_malformed_or_oversized_signature(keys: dict[str, Key]) -> None:
    records = _records(keys)
    verdicts = set()
    for message in _mangled_signatures(keys).values():
        expected, _ = _same_dkim(message, records)
        verdicts.add(expected[1][0] if expected[0] == "returned" else expected[1])
    # (the corpus reaches every verdict dkimpy has for a signature)
    assert {"pass", "fail", "permerror", "none"} <= verdicts, verdicts


def test_check_dkim_on_messages_that_make_dkimpy_raise(keys: dict[str, Key]) -> None:
    """A message that starts with a continuation line makes ``rfc822_parse`` raise an IndexError,
    which is not a DKIM error. It used to end the whole check (``authenticate_inbound`` caught it
    and put the message in the Inbox, stamped ``dmarc=temperror``); it is a
    ``permerror`` now, as the format errors dkimpy names are, and DMARC is judged with DKIM
    failed."""
    records = _records(keys)
    for message in (b" continued\r\nFrom: a@b\r\n\r\nbody", b"\tx\r\n\r\n", b" \n"):
        expected, _ = _same_dkim(message, records)
        assert expected == ("returned", ("permerror", None, "dkim=permerror")), expected
    for message in (b"no colon here\r\n\r\nbody", b"X\x01: y\r\n\r\n"):
        assert _same_dkim(message, records)[0] == (
            "returned",
            ("permerror", None, "dkim=permerror"),
        )


# --------------------------------------------------------------------------- #
# 5. ARC: the chain status, the sealer and the reading of its AAR, as they were
# --------------------------------------------------------------------------- #


def _chain(
    base: bytes,
    keys: dict[str, Key],
    hops: int,
    *,
    results: tuple[str, ...] = (),
    aar: str = "dmarc=pass header.from=sender.example",
) -> bytes:
    """``base`` sealed by ``hops`` ARC hops: each adds its own Authentication-Results (with
    ``arc=<result>`` from the second on) and its set, as ``dkim.arc_sign`` makes it."""
    content = base
    for hop in range(1, hops + 1):
        srv = f"mx{hop}.example"
        arc = "" if hop == 1 else f"; arc={results[hop - 2] if hop - 2 < len(results) else 'pass'}"
        sealed_input = (
            _own(f"{srv}; spf=pass smtp.mailfrom=alice@sender.example; {aar}{arc}") + content
        )
        arc_set = dkim.arc_sign(
            sealed_input,
            b"sel",
            f"relay{hop}.example".encode(),
            keys[f"relay{hop}"].pem,
            srv_id=srv.encode(),
        )
        content = b"".join(arc_set) + sealed_input
    return content


def _same_arc(
    message: bytes, records: Mapping[bytes, bytes | None], *, raises: Exception | None = None
) -> tuple[Any, ...]:
    old_dns = Dns(records, raises=raises)
    expected = _outcome(old_check_arc, message, dnsfunc=old_dns)
    for form, content in (("bytes", message), ("split", _split(message))):
        new_dns = Dns(records, raises=raises)
        got = _outcome(inbound_module.check_arc, content, dnsfunc=new_dns)
        assert got == expected, (form, message[:300])
        assert new_dns.calls == old_dns.calls, (form, "the dnsfunc calls")
    return expected


@pytest.mark.parametrize("piece", (1, 33, 65536))
def test_check_arc_gives_every_chain_the_verdict_it_had(
    keys: dict[str, Key], piece: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_instream(), "PIECE_BYTES", piece)
    records = _records(keys)
    seen: dict[str, int] = {}
    bases = {
        "crlf": HEAD + b"\r\nhello  \r\nworld\r\n",
        "bare LF body": HEAD + b"\r\nhello\nworld\n\n",
        "empty body": HEAD + b"\r\n",
        "no trailing newline": HEAD + b"\r\nhello \t",
        "a lone CR": HEAD + b"\r\nhel\rlo\r\n",
        "blank lines": HEAD + b"\r\n\r\nhello\r\n\r\n\r\n",
    }
    for base in bases.values():
        for hops in (1, 2, 3):
            chain = _chain(base, keys, hops)
            for message in {
                "as sealed": chain,
                "body changed": chain + b"changed\r\n",
                "header changed": chain.replace(b"Subject: Hello", b"Subject: Hellp"),
                "trailing blank lines": chain + b"\r\n\r\n",
            }.values():
                expected = _same_arc(message, records)
                seen[expected[1][0] if expected[0] == "returned" else "raised"] = (
                    seen.get(expected[1][0] if expected[0] == "returned" else "raised", 0) + 1
                )
    assert seen.get("pass", 0) >= 15 and seen.get("fail", 0) >= 20, seen


def test_check_arc_on_chains_that_fail_in_every_way(keys: dict[str, Key]) -> None:
    records = _records(keys)
    base = HEAD + b"\r\nhello\r\nworld\r\n"
    chain3 = _chain(base, keys, 3)
    cases: dict[str, bytes] = {
        "three sets": chain3,
        "an intermediate seal says cv=fail": _chain(base, keys, 3, results=("fail", "pass")),
        "the last seal says cv=fail": _chain(base, keys, 3, results=("pass", "fail")),
        "an AAR with no dmarc": _chain(base, keys, 2, aar="spf=pass"),
        "an AAR that says dmarc=fail": _chain(
            base, keys, 2, aar="dmarc=fail header.from=x.example"
        ),
        "an AAR that is not parseable": _chain(base, keys, 2, aar="; ; ;"),
        "a seal altered": chain3.replace(b"cv=pass", b"cv=none", 1),
        "a seal's b= altered": re.sub(
            rb"(ARC-Seal:[^\r]*b=)[A-Za-z0-9]{4}", rb"\g<1>AAAA", chain3, count=1
        ),
        "an AMS altered": re.sub(
            rb"(ARC-Message-Signature:[^\r]*bh=)[A-Za-z0-9]{4}", rb"\g<1>AAAA", chain3, count=1
        ),
        "a set missing": re.sub(
            rb"ARC-Seal: i=2.*?\r\n(?=[A-Z])", b"", chain3, count=1, flags=re.S
        ),
        "a set with no seal": re.sub(
            rb"ARC-Seal: i=3.*?\r\n(?=[A-Z])", b"", chain3, count=1, flags=re.S
        ),
        "instance numbers repeated": chain3.replace(b"i=3", b"i=2"),
        "instance zero": chain3.replace(b"i=1", b"i=0"),
        "a different sealer's key": chain3.replace(b"relay2.example", b"other.example"),
        "an AMS naming the seal": chain3.replace(b"h=from", b"h=arc-seal : from", 1),
        "an AMS with an unknown algorithm": chain3.replace(b"a=rsa-sha256", b"a=md5", 2),
        "an AMS with a bad c=": chain3.replace(b"c=relaxed/relaxed", b"c=bogus", 1),
        "an AMS that says simple/simple": chain3.replace(
            b"c=relaxed/relaxed", b"c=simple/simple", 1
        ),
        "an AMS with l=": chain3.replace(b"c=relaxed/relaxed;", b"c=relaxed/relaxed; l=5;", 1),
        "an AMS with an empty l=": chain3.replace(
            b"c=relaxed/relaxed;", b"c=relaxed/relaxed; l=;", 1
        ),
        "no ARC at all": base,
        "ARC headers with no instance": base.replace(b"Subject:", b"ARC-Seal: x\r\nSubject:", 1),
        "an oversized ARC-Seal": chain3.replace(
            b"ARC-Seal: i=1", b"ARC-Seal: x=" + b"A" * 100_000 + b"; i=1", 1
        ),
        "a malformed header": b"not a header\r\n" + chain3,
        "a continuation line first": b" cont\r\n" + chain3,
    }
    verdicts = set()
    for message in cases.values():
        expected = _same_arc(message, records)
        verdicts.add(expected[1][0] if expected[0] == "returned" else expected[1])
        _same_arc(message, {})  # no keys at all
        _same_arc(message, records, raises=RuntimeError("DNS blew up"))
    assert {"pass", "fail", "none"} <= verdicts, verdicts


def test_check_arc_over_the_cap_looks_nothing_up_and_reads_no_body(keys: dict[str, Key]) -> None:
    too_many = b"".join(
        f"ARC-Seal: i={i}; a=rsa-sha256; d=example.com; s=sel; t=1; cv=none; b=bogus\r\n".encode()
        for i in range(1, inbound_module.MAX_ARC_SETS + 2)
    )
    message = too_many + b"Subject: hi\r\n\r\nbody\r\n"
    dns = Dns({})
    assert inbound_module.check_arc(message, dnsfunc=dns) == ("fail", None, False, "arc=fail")
    assert dns.calls == []


def test_the_arc_chain_reads_the_body_once_for_sets_signed_the_same_way(
    keys: dict[str, Key], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each set's AMS is hashed over the same body under the same ``c=`` and ``a=``: read once."""
    reads: list[int] = []
    real = _instream().BodyHash.update

    def counting(self: Any, piece: Any) -> None:
        reads.append(len(piece))
        real(self, piece)

    monkeypatch.setattr(_instream().BodyHash, "update", counting)
    chain = _chain(HEAD + b"\r\nhello\r\nworld\r\n", keys, 3)
    assert inbound_module.check_arc(chain, dnsfunc=Dns(_records(keys)))[0] == "pass"
    assert len(reads) == 1, f"the body was read {len(reads)} times for three sets"


# --------------------------------------------------------------------------- #
# 6. The memory of the verifications
# --------------------------------------------------------------------------- #


@pytest.fixture(scope="module")
def signed_big(big_photos: bytes, keys: dict[str, Key]) -> bytes:
    return _sign(big_photos, keys["sender"], include=(b"from", b"to", b"subject", b"date"))


@pytest.fixture(scope="module")
def sealed_big(big_photos: bytes, keys: dict[str, Key]) -> bytes:
    return _chain(big_photos, keys, 2)


def test_check_dkim_of_8_mib_costs_the_pieces_not_the_message(
    big_photos: bytes, signed_big: bytes, keys: dict[str, Key], gc_quiet: None
) -> None:
    """It was 3.64 x the message (a list of every line, the body joined again) before a single
    signature was read, and more for a signature (relaxed: a copy for each regex pass)."""
    records = _records(keys)
    for label, message in (("unsigned", big_photos), ("signed", signed_big)):
        for wrapper in (lambda m: m, _split):
            content = wrapper(message)
            peak, _held, out = _traced(
                lambda c=content: inbound_module.check_dkim(c, dnsfunc=Dns(records))
            )
            assert out[0] == ("none" if label == "unsigned" else "pass"), (label, out)
            assert peak <= 0.3 * len(message), (label, _times(peak, message))


def test_check_arc_of_8_mib_costs_the_pieces_not_the_message(
    big_photos: bytes, sealed_big: bytes, keys: dict[str, Key], gc_quiet: None
) -> None:
    records = _records(keys)
    for label, message in (("unsealed", big_photos), ("sealed", sealed_big)):
        for wrapper in (lambda m: m, _split):
            content = wrapper(message)
            peak, _held, out = _traced(
                lambda c=content: inbound_module.check_arc(c, dnsfunc=Dns(records))
            )
            assert out[0] == ("none" if label == "unsealed" else "pass"), (label, out)
            assert peak <= 0.3 * len(message), (label, _times(peak, message))


def test_the_from_domains_and_the_digest_of_8_mib_copy_nothing(
    big_photos: bytes, gc_quiet: None
) -> None:
    from pyexchangeserver.smtp.duplicates import Fingerprint, content_digest

    for label, fn in (
        ("_from_domains", lambda: inbound_module._from_domains(big_photos)),
        # (the From stage of the pipeline reads the From the ways a client may, and
        # still only the header block)
        ("_author_domains", lambda: inbound_module._author_domains(big_photos)),
        ("_from_domain", lambda: inbound_module._from_domain(big_photos)),
        ("message_id_of", lambda: message_id_of(big_photos)),
        ("content_digest", lambda: content_digest(big_photos)),
        ("Fingerprint", lambda: Fingerprint(big_photos).digest),
        ("_count_arc_seal_headers", lambda: inbound_module._count_arc_seal_headers(big_photos)),
    ):
        peak, _held, _ = _traced(fn)
        assert peak <= 0.02 * len(big_photos), (label, _times(peak, big_photos))


def test_dkimpy_never_parses_more_than_a_header_block_of_an_inbound_message(
    keys: dict[str, Key], signed_big: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    sizes: list[int] = []
    real = dkim.rfc822_parse

    def spy(message: bytes) -> Any:
        sizes.append(len(message))
        return real(message)

    monkeypatch.setattr(dkim, "rfc822_parse", spy)
    records = _records(keys)
    inbound_module.check_dkim(signed_big, dnsfunc=Dns(records))
    inbound_module.check_arc(signed_big, dnsfunc=Dns(records))
    assert sizes and max(sizes) < 4096, sizes


# --------------------------------------------------------------------------- #
# 7. The From, the Message-ID and the digest
# --------------------------------------------------------------------------- #


def _from_corpus() -> dict[str, bytes]:
    body = b"\r\nhello\r\n"
    cases = {
        "one address": b"From: alice@sender.example\r\n" + body,
        "a display name": b'From: "Doe, John" <john@example.com>\r\n' + body,
        "a list": b"From: a@x.example, b@y.example\r\n" + body,
        "two From headers": b"From: a@x.example\r\nFrom: b@y.example\r\n" + body,
        "the same domain twice": b"From: a@x.example, b@X.example.\r\n" + body,
        "more than the cap": b"From: "
        + b", ".join(f"u@d{i}.example".encode() for i in range(9))
        + b"\r\n"
        + body,
        "a group": b"From: undisclosed-recipients:;\r\n" + body,
        "no address": b"From: nobody\r\n" + body,
        "empty": b"From:\r\n" + body,
        "no From": b"Subject: s\r\n" + body,
        "folded": b"From: Alice\r\n <alice@sender.example>\r\n" + body,
        "bare LF": b"From: a@x.example\n\nbody\n",
        "an LF header block closed by a CRLF": b"From: a@x.example\nTo: b@y\n\r\nFrom: c@z\r\n",
        "a lone CR in a header": b"From: a@x.example\rTo: b@y\r\n" + body,
        "a lone CR as the blank line": b"Subject: s\rFrom: a@x.example\r\r\rFrom: b@y.example\r\n",
        "a From in the body": b"Subject: s\r\n\r\nFrom: a@x.example\r\n",
        "a From after a bad line": b"Subject: s\r\nnot a header\r\nFrom: a@x.example\r\n\r\nb",
        "a blank line first": b"\r\nFrom: a@x.example\r\n\r\nb",
        "a unix From line": b"From a@x.example Wed Oct 28 09:30:00 2026\r\nFrom: b@y.example\r\n"
        + body,
        "no blank line": b"From: a@x.example\r\nTo: b@y.example\r\n",
        "empty message": b"",
        "8-bit, UTF-8": "From: Café <a@x.example>\r\n".encode() + body,
        "8-bit, Latin-1": b"From: Caf\xe9 <a@x.example>\r\n" + body,
        "an RFC 2047 name": b"From: =?utf-8?q?Caf=C3=A9?= <a@x.example>\r\n" + body,
        "NUL and control bytes": b"From: a\x00@x.example\r\n" + body,
        "an angle bracket mess": b"From: <<a@x.example>\r\n" + body,
        "comments": b"From: a@x.example (a comment (nested))\r\n" + body,
        "a quoted local part": b'From: "a b"@x.example\r\n' + body,
        "a huge value": b"From: " + b"a" * 100_000 + b"@x.example\r\n" + body,
    }
    # the charset of the body, which decides how mime.parse_header_block reads a legacy header
    for charset, encoded in (
        ("shift_jis", "表".encode("shift_jis")),
        ("gb2312", "中".encode("gb2312")),
    ):
        cases[f"8-bit {charset} header, a multipart body that says so"] = (
            b'From: "' + encoded + b'" <a@x.example>\r\nTo: b@y.example\r\n'
            b'Content-Type: multipart/mixed; boundary="B"\r\n\r\n--B\r\n'
            + f"Content-Type: text/plain; charset={charset}\r\n\r\n".encode()
            + encoded
            + b"\r\n--B--\r\n"
        )
        cases[f"8-bit {charset} header, a text body that says so"] = (
            b'From: "'
            + encoded
            + b'" <a@x.example>\r\n'
            + f"Content-Type: text/plain; charset={charset}\r\n\r\n".encode()
            + encoded
            + b"\r\n"
        )
    cases.update(_stamp_corpus())
    cases.update({f"random {i}": m for i, m in enumerate(_random_messages(1200, seed=30))})
    return cases


def test_the_from_domains_are_those_of_a_whole_parse() -> None:
    """``parse_header_block`` reads a header block alone only when it is ASCII or UTF-8, because
    its charset reading looks at the body. ``_from_domains`` is read with ``compat32``, which keeps
    a header as it was written, so nothing in it depends on the body: the header block is read
    alone for a block that is neither, too, and the answer is the whole message's."""
    for case, message in _from_corpus().items():
        expected = old_from_domains(message)
        assert inbound_module._from_domains(message) == expected, case
        assert inbound_module._from_domains(_split(message)) == expected, case
        single = expected[0] if len(expected) == 1 else None
        assert inbound_module._from_domain(message) == single, case
        assert inbound_module._from_domain(_split(message)) == single, case


def test_the_digest_and_the_fingerprint_are_what_they_were() -> None:
    from pyexchangeserver.smtp.duplicates import Fingerprint, content_digest

    for case, message in _from_corpus().items():
        assert content_digest(message) == old_content_digest(message), case
        fingerprint = Fingerprint(message)
        assert fingerprint.message_id == message_id_of(message), case
        assert fingerprint.digest == old_content_digest(message), case
        split = _split(message)
        parted = Fingerprint.of_parts(split.head, split.body)
        assert parted.message_id == fingerprint.message_id, case
        assert parted.digest == fingerprint.digest, case


def test_a_settled_fingerprint_holds_no_part_of_the_message() -> None:
    from pyexchangeserver.smtp.duplicates import Fingerprint

    raw = HEAD + b"\r\nhello\r\n"
    split = _split(raw)
    fingerprint = Fingerprint.of_parts(split.head, split.body)
    fingerprint.settle()
    assert fingerprint.digest == old_content_digest(raw)
    assert fingerprint._first == b"" and len(fingerprint._rest) == 0  # (not the body view)


def test_content_digest_hashes_the_body_where_it_lies() -> None:
    """The body of a stored message is hashed by ``already_delivered`` for each copy the mailbox
    has under that Message-ID, with the delivery lock held: a copy of it for each is gone."""
    from pyexchangeserver.smtp.duplicates import content_digest

    raw = _photo_message(8 * MiB, photos=8, seed=3)
    peak, _held, _ = _traced(lambda: content_digest(raw))
    assert peak <= 0.01 * len(raw), _times(peak, raw)


def test_header_block_bounds_cuts_where_header_block_cuts() -> None:
    from pyexchangeserver.content.headers import header_block, header_block_bounds

    for case, message in _from_corpus().items():
        block_end, sep_end = header_block_bounds(message)
        assert (message[:block_end], message[block_end:sep_end], message[sep_end:]) == (
            old_header_block(message)
        ), case
        assert header_block(message) == old_header_block(message), case
    assert header_block_bounds(b"") == (0, 0)
    assert header_block_bounds(b"\n\n") == (1, 2)
    assert header_block_bounds(b"a\r\n\r\n") == (3, 5)
    assert header_block_bounds(b"a\n\r\n\r\nb\n\nc") == (4, 6)  # (CRLF CRLF starts first)
    assert header_block_bounds(b"a\n\nb\r\n\r\n") == (2, 3)  # (and bare LF)


# --------------------------------------------------------------------------- #
# 8. The authentication orchestrator, over bytes and over a split message
# --------------------------------------------------------------------------- #


def _auth_inputs(keys: dict[str, Key]) -> dict[str, tuple[bytes, dict[str, Any]]]:
    good = _sign(HEAD + b"\r\n" + _SHAPES["whitespace runs"], keys["sender"])
    sealed = _chain(HEAD + b"\r\nhello\r\n", keys, 2)
    return {
        "unsigned": (HEAD + b"\r\nhello\r\n", {}),
        "signed": (good, {}),
        "tampered": (good + b"x", {}),
        "sealed by a trusted sealer": (
            sealed,
            {"arc_trusted_sealers": frozenset({"relay2.example"})},
        ),
        "sealed, tampered": (
            sealed + b"x",
            {"arc_trusted_sealers": frozenset({"relay2.example"})},
        ),
        "a message that makes dkimpy raise": (b" continued\r\nFrom: a@sender.example\r\n\r\nb", {}),
        "no header block": (b"just text", {}),
        "empty": (b"", {}),
    }


def test_authenticate_inbound_stamps_and_decides_as_it_did(
    keys: dict[str, Key], frozen: None
) -> None:
    records = _records(keys)
    resolvers = {
        "spf_resolver": lambda i, s, h: ("fail", "not authorized"),
        "dkim_dnsfunc": Dns(records),
        "dmarc_resolver": lambda name: "v=DMARC1; p=reject; adkim=r; aspf=r",
        "arc_dnsfunc": Dns(records),
    }
    dispositions: dict[str, SpecialFolder] = {}
    for case, (message, extra) in _auth_inputs(keys).items():
        options: dict[str, Any] = {
            "peer_ip": PEER["peer_ip"],
            "helo": PEER["helo"],
            "mail_from": "alice@sender.example",
            "authserv_id": OWN,
            "now": FROZEN,
            **resolvers,
            **extra,
        }
        expected = old_authenticate_inbound(message, **options)
        assert inbound_module.authenticate_inbound(message, **options) == expected, case
        split = _split(message)
        stamped, disposition = inbound_module.authenticate_inbound(split, **options)
        assert stamped is split, case
        assert (split.compose(), disposition) == expected, case
        dispositions[case] = expected[1]
    # (the corpus reaches both outcomes, and the override of a trusted sealer among them)
    assert dispositions["sealed by a trusted sealer"] == SpecialFolder.INBOX
    assert dispositions["sealed, tampered"] == SpecialFolder.JUNK
    assert dispositions["unsigned"] == SpecialFolder.JUNK


def test_authenticate_inbound_when_the_stamp_itself_fails_is_what_it_was(
    keys: dict[str, Key], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stamp that raises leaves the message as it was, and the fallback stamps ``temperror``."""
    calls: list[list[str]] = []
    real = inbound_module.stamp_inbound

    def failing_once(content: bytes, **kwargs: Any) -> bytes:
        calls.append(kwargs["methods"])
        if len(calls) == 1:
            raise RuntimeError("stamp blew up")
        return real(content, **kwargs)

    monkeypatch.setattr(inbound_module, "stamp_inbound", failing_once)
    message = HEAD + b"\r\nhello\r\n"
    options: dict[str, Any] = {
        "peer_ip": PEER["peer_ip"],
        "helo": PEER["helo"],
        "mail_from": None,
        "authserv_id": OWN,
        "now": FROZEN,
    }
    for content in (message, _split(message)):
        calls.clear()
        stamped, disposition = inbound_module.authenticate_inbound(
            content, **options, **_unreachable_dns()
        )
        raw = stamped if isinstance(stamped, bytes) else stamped.compose()
        assert disposition == SpecialFolder.INBOX
        assert calls[1] == ["dmarc=temperror"]
        assert raw.endswith(message) and b"dmarc=temperror" in raw

    def always_failing(content: bytes, **kwargs: Any) -> bytes:
        raise RuntimeError("stamp blew up")

    monkeypatch.setattr(inbound_module, "stamp_inbound", always_failing)
    stamped, disposition = inbound_module.authenticate_inbound(
        message, **options, **_unreachable_dns()
    )
    assert stamped is message and disposition == SpecialFolder.INBOX


# --------------------------------------------------------------------------- #
# 9. The delivery: the handler, its worker, and what is alive when
# --------------------------------------------------------------------------- #


@dataclass
class World:
    factory: sessionmaker[Session]
    handler: InboundHandler


def _world(tmp_path: Path, **config: Any) -> World:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'inbound.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        for address in (OWNER, OTHER):
            create_user(session, address, "pw", display_name=address.split("@")[0].title())
    full = Config(inbound_auth_enabled=True, authserv_id=OWN, **config)
    return World(factory, InboundHandler(factory, config=full))


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    monkeypatch.setattr(inbound_module, "_default_spf_resolver", lambda i, s, h: ("none", ""))
    monkeypatch.setattr(inbound_module, "_default_dkim_dnsfunc", lambda name, timeout=5: None)
    monkeypatch.setattr(inbound_module, "_default_dmarc_resolver", lambda name: None)
    return _world(tmp_path)


def _envelope(content: bytes | None, rcpts: list[str], mail_from: str = EXTERNAL) -> Envelope:
    envelope = Envelope()
    envelope.mail_from = mail_from
    envelope.rcpt_tos = list(rcpts)
    envelope.content = content
    envelope.original_content = content
    return envelope


def _session() -> SmtpSession:
    session = SmtpSession(asyncio.get_running_loop())
    # (aiosmtpd's hint says ``str``; at runtime it is the transport's peername, a tuple)
    session.peer = (PEER["peer_ip"], 4000)  # ty: ignore[invalid-assignment]
    session.host_name = PEER["helo"]
    return session


def _stored(factory: sessionmaker[Session], address: str = OTHER) -> list[bytes]:
    from pyexchangeserver.store import Item, Mailbox, user_by_address

    with session_scope(factory) as session:
        user = user_by_address(session, address)
        assert user is not None
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
        assert mailbox is not None
        return [
            item.mime_blob or b""
            for item in session.scalars(select(Item).where(Item.mailbox_id == mailbox.id))
        ]


async def test_an_inbound_delivery_of_12_mib_of_photos_peaks_at_2_6_times_the_message(
    world: World, gc_quiet: None
) -> None:
    """The peak of the handler's work, from the DATA stage's bytes to the reply: it was 4.7 x (two
    stamped copies, aiosmtpd's original and the reading, in all), beside the message that came in.
    One copy is made (the message that is stored), and the reading stands next to it."""
    await world.handler.handle_DATA(
        None, _session(), _envelope(_photo_message(300_000, seed=99), [OTHER])
    )  # (warm: imports, the thread pool, compiled patterns)
    raw = _photo_message(12 * MiB, seed=7)
    size = len(raw)
    envelope = _envelope(raw, [OTHER])
    del raw
    gc.collect()
    tracemalloc.start(1)
    try:
        base = tracemalloc.get_traced_memory()[0]
        tracemalloc.reset_peak()
        reply = await world.handler.handle_DATA(None, _session(), envelope)
        peak = tracemalloc.get_traced_memory()[1] - base
    finally:
        tracemalloc.stop()
    assert reply == "250 Message accepted for delivery"
    assert peak <= 2.6 * size, f"{peak / size:.2f} x the message"
    stored = _stored(world.factory)[-1]  # (the warm-up message is the first)
    assert len(stored) > size and stored.endswith(b"--B0--\r\n")


async def test_the_original_is_gone_before_the_reading_starts(
    world: World, monkeypatch: pytest.MonkeyPatch, gc_quiet: None
) -> None:
    """Counted from before the message exists, so that the message is in the count: one copy of it
    is alive when ``prepare_delivery`` begins (the one that is stored), and not aiosmtpd's beside
    it (or two stamped copies beside that). Beside it is what the one reading of the message holds
    (made with the header check at the end of DATA: the decoded
    photos, which the delivery stores its rows from); a second copy of the message would be 1.0 x
    more than that."""
    live: list[int] = []
    real = inbound_module.prepare_delivery
    base = [0]

    def watching(raw: bytes, **kwargs: Any) -> Any:
        live.append(tracemalloc.get_traced_memory()[0] - base[0])
        return real(raw, **kwargs)

    monkeypatch.setattr(inbound_module, "prepare_delivery", watching)
    tracemalloc.start(1)
    try:
        base[0] = tracemalloc.get_traced_memory()[0]
        envelope = _envelope(_photo_message(4 * MiB, seed=8), [OTHER])
        size = len(envelope.content or b"")
        await world.handler.handle_DATA(None, _session(), envelope)
    finally:
        tracemalloc.stop()
    assert len(live) == 1
    from pyexchangeserver.content.mime import parse_message

    reading = sum(
        len(a.content) for a in parse_message(_photo_message(4 * MiB, seed=8)).attachments
    )
    assert 0.95 * size <= live[0] <= 1.15 * size + reading, f"{live[0] / size:.2f} x the message"


async def test_the_handler_lets_go_of_the_envelopes_message(world: World) -> None:
    envelope = _envelope(_photo_message(200_000, seed=9), [OTHER])
    reply = await world.handler.handle_DATA(None, _session(), envelope)
    assert reply == "250 Message accepted for delivery"
    assert envelope.content is None and envelope.original_content is None
    (stored,) = _stored(world.factory)
    assert stored.startswith(
        b"Return-Path: <" + EXTERNAL.encode() + b">\r\nAuthentication-Results:"
    )


async def test_a_delivery_logs_the_size_of_the_message_it_accepted(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    raw = _photo_message(150_000, seed=11)
    with caplog.at_level(logging.INFO, logger="pyexchangeserver.smtp.auth"):
        await world.handler.handle_DATA(None, _session(), _envelope(raw, [OTHER]))
    lines = [
        r.getMessage() for r in caplog.records if "message accepted (inbound)" in r.getMessage()
    ]
    assert len(lines) == 1 and f"size={len(raw)}" in lines[0], lines


def test_a_handoff_gives_the_message_once() -> None:
    handoff = inbound_module.Handoff(b"message")
    assert handoff.take() == b"message"
    with pytest.raises(ValueError):
        handoff.take()


def test_deliver_takes_a_message_from_a_handoff_or_as_bytes(world: World) -> None:
    for index, wrap in enumerate((lambda b: b, inbound_module.Handoff)):
        raw = _photo_message(60_000, photos=2, seed=20 + index)
        keys = world.handler._deliver([OTHER], wrap(raw), **PEER, mail_from=EXTERNAL)
        assert len(keys) == 1
    assert len(_stored(world.factory)) == 2


async def test_the_data_stage_keeps_no_name_for_the_message_while_the_handler_runs() -> None:
    """``smtp_DATA`` kept ``content`` and ``original_content`` as locals for as long as its hook
    ran: two more references to the message after the envelope's. A handler that takes the message
    and clears the envelope is then the only holder."""
    from pyexchangeserver.smtp.datastage import DataStageSMTP

    def baseline() -> int:
        held = b"".join([b"x" * 100, b"y"])
        return sys.getrefcount(held)  # (the one name, and the argument)

    refs: list[int] = []

    class Probe:
        async def handle_DATA(self, server: Any, session: Any, envelope: Any) -> str:  # noqa: N802
            content = envelope.content
            envelope.content = None
            envelope.original_content = None
            refs.append(sys.getrefcount(content))
            return "250 OK recorded"

    server = await asyncio.get_running_loop().create_server(
        lambda: DataStageSMTP(Probe(), hostname="mx.test.example"), host="127.0.0.1", port=0
    )
    port = server.sockets[0].getsockname()[1]
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)

        async def read_line() -> bytes:
            return await asyncio.wait_for(reader.readline(), 30)

        assert (await read_line()).startswith(b"220")
        writer.write(b"EHLO client.test\r\n")
        while not (await read_line()).startswith(b"250 "):
            pass
        writer.write(b"MAIL FROM:<a@example.com>\r\nRCPT TO:<b@example.com>\r\nDATA\r\n")
        assert (await read_line()).startswith(b"250")
        assert (await read_line()).startswith(b"250")
        assert (await read_line()).startswith(b"354")
        writer.write(b"Subject: s\r\n\r\n" + b"x" * 500 + b"\r\n.\r\nQUIT\r\n")
        assert (await read_line()).startswith(b"250 OK recorded")
        writer.close()
    finally:
        server.close()
        await server.wait_closed()
    assert refs == [baseline()], refs


# --------------------------------------------------------------------------- #
# 10. What a delivery stores and relays, through the real handler
# --------------------------------------------------------------------------- #


class _Spy:
    """What a delivery handed on: the message ``prepare_delivery`` read, the fingerprint
    ``already_delivered`` was given, the folder the copy was stored in."""

    def __init__(self) -> None:
        self.raw: list[bytes] = []
        self.fingerprints: list[tuple[str | None, str]] = []
        self.folders: list[SpecialFolder] = []


@pytest.fixture
def spy(monkeypatch: pytest.MonkeyPatch) -> _Spy:
    seen = _Spy()
    monkeypatch.setattr(
        inbound_module,
        "prepare_delivery",
        lambda raw, **_kwargs: (seen.raw.append(bytes(raw)), SimpleNamespace(raw=raw))[1],
    )

    def store(session: Session, mailbox: Any, prepared: Any, **kwargs: Any) -> None:
        seen.folders.append(kwargs["folder_role"])

    monkeypatch.setattr(inbound_module, "store_delivery", store)

    def not_a_retry(session: Session, mailbox: Any, fingerprint: Any, **kwargs: Any) -> bool:
        seen.fingerprints.append((fingerprint.message_id, fingerprint.digest))
        return False

    monkeypatch.setattr(inbound_module, "already_delivered", not_a_retry)
    return seen


def _deliver_options(**extra: Any) -> dict[str, Any]:
    return {**PEER, "mail_from": EXTERNAL, **extra}


def test_deliver_stores_the_message_the_stamps_made_for_every_shape_of_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spy: _Spy, frozen: None
) -> None:
    """The real handler, for each configuration of the pipeline (rspamd on or off, a verdict, the
    sender, the authentication) over the corpus: what is read and stored is what the stamps of
    the code before the item made, the digest the retry check compares is the same, and so is the
    folder it is filed in."""
    monkeypatch.setattr(inbound_module, "_default_spf_resolver", lambda i, s, h: ("pass", ""))
    monkeypatch.setattr(inbound_module, "_default_dkim_dnsfunc", lambda name, timeout=5: None)
    monkeypatch.setattr(inbound_module, "_default_dmarc_resolver", lambda name: None)
    corpus = _stamp_corpus()
    corpus.update({f"random {i}": m for i, m in enumerate(_random_messages(120, seed=40))})
    for pipeline, options in PIPELINES.items():
        engine_dir = tmp_path / pipeline.replace(" ", "_").replace(",", "")
        engine_dir.mkdir()
        built = _world(engine_dir) if options.get("auth") else None
        factory = built.factory if built else _world(engine_dir).factory
        config = Config(inbound_auth_enabled=bool(options.get("auth")), authserv_id=OWN)
        handler = InboundHandler(
            factory,
            config=config,
            rspamd=object() if options.get("rspamd") else None,  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
        )
        for case, message in corpus.items():
            spy.raw.clear()
            spy.fingerprints.clear()
            spy.folders.clear()
            kwargs: dict[str, Any] = dict(options)
            if options.get("auth"):
                kwargs["resolvers"] = {
                    "spf_resolver": lambda i, s, h: ("pass", ""),
                    "dkim_dnsfunc": lambda name, timeout=5: None,
                    "dmarc_resolver": lambda name: None,
                }
            old = old_deliver_stamps(message, **kwargs)
            handler._deliver(
                [OWNER],
                message,
                **PEER,
                mail_from=options.get("mail_from"),
                spam=options.get("spam"),
            )
            assert spy.raw == [old.local], (pipeline, case)
            assert spy.fingerprints == [(old.message_id, old.digest)], (pipeline, case)
            assert spy.folders == [old.disposition], (pipeline, case)


def test_the_srs_relay_resends_the_message_as_it_arrived(
    tmp_path: Path, spy: _Spy, frozen: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pure relay (no local recipient) and a relay that is also delivered locally: the row the
    relay sends is the stripped message, with our verdict when there is a local copy, and never
    the Return-Path or the spam headers (which only the delivered copy carries)."""
    monkeypatch.setattr(inbound_module, "_default_spf_resolver", lambda i, s, h: ("none", ""))
    monkeypatch.setattr(inbound_module, "_default_dkim_dnsfunc", lambda name, timeout=5: None)
    monkeypatch.setattr(inbound_module, "_default_dmarc_resolver", lambda name: None)
    config = Config(
        srs_secret=SRS_SECRET, srs_domain=SRS_DOMAIN, inbound_auth_enabled=True, authserv_id=OWN
    )
    built = _world(tmp_path)
    handler = InboundHandler(built.factory, config=config)
    wrapped = srs_forward("orig@ext.example", SRS_DOMAIN, SRS_SECRET)
    srs_recipient = f"{wrapped.split('@', 1)[0]}@{SRS_DOMAIN}"
    corpus = _stamp_corpus()
    for case in ("plain", "own AR first", "everything at once", "bare LF", "no blank line"):
        message = corpus[case]
        for recipients, local in (([srs_recipient], False), ([OWNER, srs_recipient], True)):
            with session_scope(built.factory) as session:
                for row in session.scalars(select(OutboundMessage)):
                    session.delete(row)
            spy.raw.clear()
            handler._deliver(
                recipients,
                message,
                **PEER,
                mail_from="",
                spam=SpamVerdict("add header", 7.5, 6.0),
            )
            old = old_deliver_stamps(
                message,
                auth=True,
                local_recipients=local,
                mail_from="",
                spam=SpamVerdict("add header", 7.5, 6.0),
                resolvers={
                    "spf_resolver": lambda i, s, h: ("none", ""),
                    "dkim_dnsfunc": lambda name, timeout=5: None,
                    "dmarc_resolver": lambda name: None,
                },
            )
            with session_scope(built.factory) as session:
                rows = session.scalars(select(OutboundMessage)).all()
                assert [json.loads(r.envelope_to) for r in rows] == [["orig@ext.example"]], case
                assert rows[0].mime_blob == old.relayed, (case, local)
            assert spy.raw == ([old.local] if local else []), (case, local)


# --------------------------------------------------------------------------- #
# 11. Parses
# --------------------------------------------------------------------------- #


def test_a_delivery_reads_the_message_once_and_the_calendar_reader_reads_it_as_before(
    world: World,
) -> None:
    """With the authentication on, ``_from_domains`` parsed the whole message too (three whole-
    message parses of a megabyte; two once the delivery was lean: the reading, and the
    calendar reader's own pass over the same message; ONE since the one reading,
    which reads the calendar parts from the tree of the reading)."""
    raw = _photo_message(1_200_000, photos=3, seed=31)
    with lock_probe() as probe:
        world.handler._deliver([OTHER], raw, **_deliver_options())
    parses = probe.whole_parses()

    def reader(op: Any) -> str:
        functions = [frame.split(":")[1] for frame in op.stack]
        for name in ("read_tree", "parse_message", "read_calendar"):
            if name in functions:
                return name
        return functions[0]

    readers = sorted(reader(op) for op in parses)
    assert readers == ["read_tree"], [op.describe() for op in parses]
    checks = (
        "_from_domains",
        "_author_domains",
        "authenticate_inbound",
        "check_dkim",
        "check_arc",
        "content_digest",
    )
    assert not [op for op in parses if any(name in f for f in op.stack for name in checks)]
    assert len(_stored(world.factory)) == 1


#: The functions that read the From of a delivery (the strict reader alone, and now
#: the union of the readers the pipeline judges).
_FROM_STAGES = ("_from_domains", "_author_domains")


async def test_through_the_smtp_handler_the_structure_check_is_the_one_other_parse(
    world: World,
) -> None:
    """``handle_DATA`` also checks the structure of a message that has parts (the limits of the
    front door: not this test's): that, the reading and the calendar reader (three parses).
    With the one reading the check is made as the message is read, and the one reading is what
    the delivery takes the calendar parts from too: one parse. Not a second for the From."""
    raw = _photo_message(1_200_000, photos=3, seed=32)
    with lock_probe() as probe:
        await world.handler.handle_DATA(None, _session(), _envelope(raw, [OTHER]))
    sites = [op.stack for op in probe.whole_parses()]
    assert len(sites) == 1, [op.describe() for op in probe.whole_parses()]
    assert not [stack for stack in sites if any(name in f for f in stack for name in _FROM_STAGES)]


# --------------------------------------------------------------------------- #
# 12. Pins
# --------------------------------------------------------------------------- #

_PINNED_SOURCES = {
    # sha256 of dkimpy 1.1.8's source of what smtp/instream.py mirrors or relies on
    "DomainSigner.verify_sig_process": (
        "ab008897178aa566719f17da464ac72f4e7aac920559a2a78ad382c9613d4820"
    ),
    "rfc822_parse": "7f14c5bce64fa86ac63e49be581b33178a98d15ebe241789445f21e1fce8b3a6",
    "arc_verify": "ff5788d9f262cb9dedfd8fdbe40b82a5106e491abafa68c3974756861f3835b2",
    "canonicalization (the module)": (
        "86c85952ac069fcf5f4eb012dc5a4b2001feb395884876583372072eb0cd686c"
    ),
    "hash_headers": "216b8155ca91b6f828fde690bad5bdc745699a9a2a8abddebd43d7bf4038ce83",
}


def _source_hash(name: str) -> str:
    import dkim.canonicalization

    target = {
        "DomainSigner.verify_sig_process": dkim.DomainSigner.verify_sig_process,
        "rfc822_parse": dkim.rfc822_parse,
        "arc_verify": dkim.arc_verify,
        "canonicalization (the module)": dkim.canonicalization,
        "hash_headers": dkim.hash_headers,
    }[name]
    return hashlib.sha256(inspect.getsource(target).encode()).hexdigest()


def test_the_installed_dkimpy_is_the_one_whose_source_was_read() -> None:
    assert metadata.version("dkimpy") == "1.1.8"
    for name, expected in _PINNED_SOURCES.items():
        assert _source_hash(name) == expected, (
            f"dkimpy's {name} is not the source that was mirrored"
        )


def test_pyproject_and_the_lock_pin_dkimpy_exactly() -> None:
    root = Path(__file__).resolve().parents[2]
    declared = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"][
        "dependencies"
    ]
    assert "dkimpy[ARC]==1.1.8" in declared
    lock = tomllib.loads((root / "uv.lock").read_text(encoding="utf-8"))
    versions = {p["name"]: p["version"] for p in lock["package"]}
    assert versions["dkimpy"] == "1.1.8"


def test_the_private_pieces_of_dkimpy_the_verifier_uses_exist() -> None:
    for name in ("DomainSigner", "DKIM", "ARC", "CanonicalizationPolicy", "HASH_ALGORITHMS"):
        assert hasattr(dkim, name), name
    assert hasattr(dkim.DomainSigner, "verify_sig_process")
    assert hasattr(dkim, "InvalidCanonicalizationPolicyError")


# --------------------------------------------------------------------------- #
# 13. The SMTP session end to end: nothing a sender sees changes
# --------------------------------------------------------------------------- #


async def test_a_message_over_smtp_is_answered_and_stored_as_before(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyexchangeserver.__main__ import _inbound_smtp_factory

    server = await asyncio.get_running_loop().create_server(
        _inbound_smtp_factory(world.handler, None), host="127.0.0.1", port=0
    )
    port = server.sockets[0].getsockname()[1]
    raw = _photo_message(400_000, photos=2, seed=50)
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)

        async def line() -> bytes:
            return await asyncio.wait_for(reader.readline(), 30)

        assert (await line()).startswith(b"220")
        writer.write(b"EHLO relay.remote.example\r\n")
        while not (await line()).startswith(b"250 "):
            pass
        writer.write(f"MAIL FROM:<{EXTERNAL}>\r\nRCPT TO:<{OTHER}>\r\nDATA\r\n".encode())
        assert (await line()).startswith(b"250")
        assert (await line()).startswith(b"250")
        assert (await line()).startswith(b"354")
        writer.write(re.sub(rb"(?m)^\.", b"..", raw) + b".\r\nQUIT\r\n")
        reply = await line()
        writer.close()
    finally:
        server.close()
        await server.wait_closed()
    assert reply == b"250 Message accepted for delivery\r\n"
    (stored,) = _stored(world.factory)
    assert stored.endswith(raw) and stored.startswith(b"Return-Path: <" + EXTERNAL.encode() + b">")
