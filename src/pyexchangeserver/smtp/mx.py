"""MX resolution for direct-to-MX outbound delivery.

Resolves a recipient domain's mail exchangers per [RFC 5321] §5: an explicit
MX lookup first (best-preference-first, with the §5.1 tie-randomization for
equal-preference records), falling back to the domain's own A/AAAA (the
"implicit MX") when no MX rrset is published. A single MX pointing at the
DNS root is a [RFC 7505] null MX — a published "this domain accepts no
mail", which is a permanent refusal, not a retry target.

Every outcome — NXDOMAIN, a temporary DNS failure, a null MX, no exchanger
at all — is raised as an :class:`MxResolutionError` carrying an SMTP-shaped
``code``/``text`` so the caller (:func:`.outbound.direct_mx_sender`) can
synthesize a per-recipient ``aiosmtplib.SMTPRecipientRefused`` and let the
existing relay classifier (:mod:`.outbound`) render/route it exactly like a
live SMTP reply, with no separate DNS-failure code path.

dnspython's resolver is blocking; callers MUST invoke :func:`resolve_mx` via
``asyncio.to_thread`` (never directly on the event loop).
"""

from __future__ import annotations

import random
from typing import Any

import dns.exception
import dns.name
import dns.rdatatype
import dns.resolver

# Bounds every DNS round trip resolve_mx issues. A *fresh* Resolver always
# gets this explicit lifetime — never the module-level default resolver,
# whose lifetime is unbounded — mirroring inbound.py's DNS_LOOKUP_TIMEOUT
# pattern for the inbound-auth pipeline (SPF/DKIM/DMARC).
MX_DNS_TIMEOUT = 5.0


class MxResolutionError(Exception):
    """An MX-resolution outcome that must fail delivery to the domain.

    ``code``/``text`` are SMTP-reply-shaped (e.g. ``550``, ``"5.1.2 ..."``)
    purely so the caller can build a per-recipient
    ``aiosmtplib.SMTPRecipientRefused(code, text, recipient)`` and hand it to
    the existing relay verdict machinery unchanged.
    """

    def __init__(self, code: int, text: str) -> None:
        super().__init__(f"{code} {text}")
        self.code = code
        self.text = text


class MxPermanentError(MxResolutionError):
    """A 5xx verdict — retrying resolution cannot succeed."""


class MxTemporaryError(MxResolutionError):
    """A 4xx verdict — transient DNS trouble, worth retrying later."""


def _new_resolver() -> dns.resolver.Resolver:
    resolver = dns.resolver.Resolver()
    resolver.lifetime = MX_DNS_TIMEOUT
    return resolver


def _has_address(resolver: Any, domain: str) -> bool:
    """True if `domain` has an A or AAAA record ([RFC 5321] §5 implicit MX)."""
    for rdtype in (dns.rdatatype.A, dns.rdatatype.AAAA):
        try:
            answer = resolver.resolve(domain, rdtype, raise_on_no_answer=False)
        except dns.resolver.NXDOMAIN:
            raise
        except (dns.resolver.NoNameservers, dns.exception.Timeout) as exc:
            raise MxTemporaryError(451, "4.4.3 DNS temporary failure") from exc
        if answer.rrset:
            return True
    return False


def resolve_mx(domain: str, *, resolver: Any = None) -> list[str]:
    """Best-preference-first MX host list for `domain`.

    Always raises :class:`MxPermanentError`/:class:`MxTemporaryError` — never a bare
    dnspython exception — so the caller can turn any verdict into a
    per-recipient SMTP refusal code. ``resolver`` is injectable for tests
    (anything exposing ``.resolve(name, rdtype, raise_on_no_answer=...)``);
    production always gets a *fresh* :class:`dns.resolver.Resolver` with an
    explicit bounded ``lifetime`` (see :func:`_new_resolver`).
    """
    resolver = resolver if resolver is not None else _new_resolver()
    try:
        answer = resolver.resolve(domain, dns.rdatatype.MX, raise_on_no_answer=False)
    except dns.resolver.NXDOMAIN as exc:
        raise MxPermanentError(550, "5.1.2 recipient domain not found") from exc
    except (dns.resolver.NoNameservers, dns.exception.Timeout) as exc:
        raise MxTemporaryError(451, "4.4.3 DNS temporary failure") from exc
    except (dns.exception.SyntaxError, dns.name.NameTooLong) as exc:
        # `domain` failed dns.name parsing before any query left the resolver
        # (empty label "a..b", a label over 63 octets, a name over 255 octets
        # once encoded, a bad escape, ...). No retry ever fixes a malformed
        # name, so this is a permanent verdict, not transient DNS trouble.
        raise MxPermanentError(550, "5.1.2 recipient domain name is malformed") from exc
    except dns.exception.DNSException as exc:
        # Catch-all honoring this function's contract ("never a bare
        # dnspython exception"): any dnspython outcome not already named
        # above. Unclassified DNS-layer trouble is treated as transient so
        # the message is retried rather than permanently dropped.
        raise MxTemporaryError(451, "4.4.3 DNS temporary failure") from exc

    rrset = answer.rrset
    if not rrset:
        # No MX published: RFC 5321 §5.1 implicit MX — fall back to the
        # domain's own address record before giving up.
        try:
            has_address = _has_address(resolver, domain)
        except dns.resolver.NXDOMAIN as exc:
            raise MxPermanentError(550, "5.1.2 recipient domain not found") from exc
        if has_address:
            return [domain]
        raise MxPermanentError(550, "5.1.2 recipient domain has no mail exchanger")

    records = list(rrset)
    if len(records) == 1 and records[0].exchange == dns.name.root:
        # [RFC 7505] null MX: the domain has published "I accept no mail".
        raise MxPermanentError(550, "5.1.10 recipient domain does not accept mail (null MX)")

    # [RFC 5321] §5.1: MX records MUST be tried in preference order; ties
    # (equal preference) SHOULD be randomized. Shuffle first so equal-
    # preference groups randomize, then a *stable* sort by preference keeps
    # that random order within each preference tier.
    random.shuffle(records)
    records.sort(key=lambda record: record.preference)
    hosts = [
        record.exchange.to_text(omit_final_dot=True)
        for record in records
        if record.exchange != dns.name.root
    ]
    if not hosts:
        raise MxPermanentError(550, "5.1.10 recipient domain does not accept mail (null MX)")
    return hosts
