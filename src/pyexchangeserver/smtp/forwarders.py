"""Per-user trusted forwarders: what lets a forwarded message that failed DMARC leave Junk.

Mail a user forwards to their mailbox here from an Outlook.com or Gmail account has its body
rebuilt on the way, so the original sender's DKIM fails, and a sender with ``p=reject`` is then a
DMARC failure although the provider itself checked it and said ``dmarc=pass``. The ARC override
cannot help (these providers add no usable seal); what the message does carry is the provider's own
``Authentication-Results`` field and an envelope sender that is the user's own forwarding account.

This module is the pure part of that decision (no database, no DNS):

* :func:`provider_table`: which envelope domains have a provider, and the authserv-id it writes;
* :func:`envelope_matches`: whether the envelope MAIL FROM is an address one user listed
  (the forwarders add ``+tag`` or SRS text to the local part);
* :func:`provider_vouches`: whether EVERY ``Authentication-Results`` field of that provider says
  ``dmarc=pass`` for the From domain this server judged.

``smtp.inbound`` combines them with SPF and the DMARC verdict; ``docs/decisions.md`` says why.
"""

from __future__ import annotations

import re
from collections.abc import Mapping

import authres

from ..content.headers import (
    AuthresBudget,
    authserv_id_claim,
    group_header_lines,
    header_block_bounds,
    header_group_name,
    normalize_authserv_id,
    split_header_lines,
)
from ..mailaddr import ascii_lower, domain_a_label, split_address

#: The most addresses one user may list.
MAX_FORWARDERS = 20

_MICROSOFT = "mx.microsoft.com"
_GOOGLE = "mx.google.com"

#: Microsoft's consumer mail domains: its forwarding writes ``mx.microsoft.com``.
_MICROSOFT_DOMAINS = [
    "outlook.com",
    "hotmail.com",
    "live.com",
    "msn.com",
    "hotmail.co.uk",
    "live.co.uk",
    "hotmail.fr",
    "live.fr",
    "outlook.fr",
    "hotmail.de",
    "live.de",
    "outlook.de",
    "hotmail.it",
    "live.it",
    "outlook.it",
    "hotmail.es",
    "outlook.es",
    "hotmail.nl",
    "live.nl",
    "hotmail.be",
    "live.be",
    "outlook.be",
    "hotmail.ca",
    "live.ca",
    "hotmail.com.au",
    "live.com.au",
    "outlook.com.au",
    "hotmail.co.jp",
    "live.jp",
    "outlook.jp",
    "hotmail.se",
    "live.se",
]

#: Envelope domain -> the authserv-id its provider writes. Built in; the operator adds to it
#: (``PYEXCHANGE_FORWARDER_PROVIDERS``) for, say, a Google Workspace domain.
BUILTIN_PROVIDERS: Mapping[str, str] = {
    **dict.fromkeys(_MICROSOFT_DOMAINS, _MICROSOFT),
    "gmail.com": _GOOGLE,
    "googlemail.com": _GOOGLE,
}

#: What the settings page tells a user about the domains that work (the operator's come after).
SUPPORTED_TEXT = "Outlook.com (Outlook, Hotmail, Live and MSN addresses) and Gmail"


def provider_table(extra: tuple[tuple[str, str], ...] = ()) -> dict[str, str]:
    """The built-in providers with the operator's ``(domain, authserv-id)`` pairs added; a pair
    for a built-in domain replaces it."""
    table = dict(BUILTIN_PROVIDERS)
    table.update(extra)
    return table


def provider_of(domain: str, table: Mapping[str, str]) -> str | None:
    """The authserv-id of the provider of ``domain`` (an exact domain, as an A-label), or None."""
    try:
        return table.get(domain_a_label(domain))
    except ValueError:
        return None


def envelope_matches(mail_from: str | None, listed: str) -> bool:
    """Whether the envelope sender ``mail_from`` is the address ``listed`` (as a user stored it,
    see :func:`~pyexchangeserver.mailaddr.fold_address`): the same domain, and a local part that is
    the listed one, or the listed one followed by ``+`` and anything (the tag Gmail writes, the SRS
    text Outlook.com writes). ``name@x`` matches ``name+tag@x``, never ``namex@x``."""
    if not mail_from:
        return False
    local, domain = split_address(mail_from)
    want_local, want_domain = split_address(listed)
    if not (local and domain and want_local and want_domain):
        return False
    try:
        if domain_a_label(domain) != domain_a_label(want_domain):
            return False
    except ValueError:
        return False
    local, want_local = ascii_lower(local), ascii_lower(want_local)
    return local == want_local or local.startswith(want_local + "+")


def provider_vouches(
    head: bytes, authserv_id: str, from_domain: str, org_domain: str | None = None
) -> bool:
    """Whether the provider named ``authserv_id`` vouches for ``from_domain`` in ``head`` (the
    message's header block).

    At least one ``Authentication-Results`` field (that exact name: not ``ARC-`` or ``-Original``)
    must carry the authserv-id (case and a trailing dot ignored; a version after it is allowed), and
    EVERY such field must carry a ``dmarc`` result that is ``pass`` with ``header.from`` equal to
    ``from_domain`` or to ``org_domain``, its organizational domain (Gmail writes that one: From
    ``lists.example.ac.uk`` is ``header.from=example.ac.uk`` there), all of them: a sender can add a
    forged field of the provider's name, but not remove the one the provider put on, so a real
    ``fail`` beside a forged ``pass`` is a no.
    Comments are not read (``authres`` skips them). A field of the provider's that cannot be read
    is a no.
    """
    names = {_bare(from_domain)}
    if org_domain:
        names.add(_bare(org_domain))
    target = normalize_authserv_id(authserv_id.strip()).lower()
    block_end, _sep_end = header_block_bounds(head)
    budget = AuthresBudget()
    seen = False
    for group in group_header_lines(split_header_lines(head[:block_end])):
        if header_group_name(group).lower() != b"authentication-results":
            continue
        claims, in_full = authserv_id_claim(group, target, budget)
        if not claims:
            continue
        if not in_full:
            return False
        parsed = _parse(b"".join(group).decode("utf-8", "replace"))
        if parsed is None:
            return False
        if normalize_authserv_id(parsed.authserv_id or "").lower() != target:
            return False
        dmarc = [r for r in parsed.results if str(r.method).lower() == "dmarc"]
        if not dmarc or not all(_passes_for(r, names) for r in dmarc):
            return False
        seen = True
    return seen


#: ``Authentication-Results:`` and an authserv-id that ends in a dot, which ``authres`` rejects
#: although a trailing dot is ignored when ids are compared.
_DOTTED_ID = re.compile(r"(?i)^(\s*authentication-results\s*:\s*)([^\s;()\"]+)\.(?=[\s;(])")


def _parse(text: str) -> authres.AuthenticationResultsHeader | None:
    for candidate in (text, _DOTTED_ID.sub(r"\1\2", text, count=1)):
        try:
            return authres.AuthenticationResultsHeader.parse(candidate)
        except Exception:  # noqa: BLE001 - untrusted header content must never raise
            continue
    return None


def _bare(domain: str) -> str:
    """``domain`` as names are compared here: no space or trailing dot, lower case."""
    return domain.strip().rstrip(".").lower()


def _passes_for(result: authres.BaseAuthenticationResult, names: set[str]) -> bool:
    """Whether one ``dmarc=`` result is a ``pass`` whose ``header.from`` is one of ``names``."""
    if str(getattr(result, "result", "")).lower() != "pass":
        return False
    for prop in getattr(result, "properties", ()):
        if str(prop.type).lower() == "header" and str(prop.name).lower() == "from":
            value = str(prop.value).strip().rstrip(".")
            try:
                value = domain_a_label(value)
            except ValueError:
                return False
            if value in names:
                return True
    return False
