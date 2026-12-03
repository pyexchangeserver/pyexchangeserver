"""Mail: was this message authenticated as coming from the domain it says it is from?

"Always load remote content from this sender" is a promise about a sender, and the only thing the
store has to name the sender is the ``From`` header, which anyone can write. So the standing
allowance is honoured only for a message our own inbound pipeline vouched for: the
``Authentication-Results`` header the server stamps on delivery (``smtp.inbound.stamp_inbound``,
``PYEXCHANGE_INBOUND_AUTH``, named by ``PYEXCHANGE_INBOUND_AUTHSERV_ID``) says ``dmarc=pass`` for
the ``From`` domain, or ``dkim=pass`` with a signing domain that covers it.

Only the topmost header that names our authserv-id is read: ours is prepended, and any copy a
sender wrote under our name is removed before ours is added (RFC 8601 section 5), so a lookalike
further down is never the one believed. Reading it is cheap and bounded: the headers of the message
(``model.MIME_HEAD_BYTES`` of it), one header group handed to ``authres`` within the same limits
the stamping side uses (:class:`~pyexchangeserver.content.headers.AuthresBudget`).
"""

from __future__ import annotations

import authres

from ....content.headers import (
    AuthresBudget,
    authserv_id_claim,
    group_header_lines,
    header_block,
    header_group_name,
    normalize_authserv_id,
    split_header_lines,
)


def domain_of(address: str) -> str:
    """The lower-case domain of an address (``""`` when there is none)."""
    return address.rpartition("@")[2].strip().rstrip(".").lower() if "@" in address else ""


def _covers(signing_domain: str, from_domain: str) -> bool:
    """A DKIM ``d=`` domain that is the ``From`` domain or a parent of it (the signer may sign
    for its subdomains; the reverse says nothing about the parent)."""
    return bool(signing_domain) and (
        from_domain == signing_domain or from_domain.endswith("." + signing_domain)
    )


def authenticated_for(head: bytes, from_address: str, authserv_id: str | None) -> bool:
    """Whether the message whose first bytes are ``head`` was authenticated, by our own stamped
    ``Authentication-Results`` (``authserv_id``), as sent from the domain of ``from_address``.
    ``False`` when the server stamps nothing (``authserv_id`` is ``None``), when there is no such
    header, or when it does not say so."""
    from_domain = domain_of(from_address)
    if not authserv_id or not from_domain:
        return False
    target = normalize_authserv_id(authserv_id.strip()).lower()
    block, _separator, _rest = header_block(head)
    budget = AuthresBudget()
    for group in group_header_lines(split_header_lines(block)):
        if header_group_name(group).lower() != b"authentication-results":
            continue
        claims, in_full = authserv_id_claim(group, target, budget)
        if not claims:
            continue
        # the topmost header that names us is the one we stamped; if it is too big to read, or
        # unreadable, nothing is believed
        return in_full and _vouches(b"".join(group).decode("utf-8", "replace"), from_domain)
    return False


def _vouches(header: str, from_domain: str) -> bool:
    try:
        parsed = authres.AuthenticationResultsHeader.parse(header)
    except Exception:  # noqa: BLE001 - header text from outside must never raise
        return False
    for result in parsed.results:
        if getattr(result, "result", None) != "pass":
            continue
        method = getattr(result, "method", None)
        wanted = {"dmarc": ("header", "from"), "dkim": ("header", "d")}.get(method or "")
        if wanted is None:
            continue
        for prop in result.properties:
            if (prop.type, prop.name) != wanted:
                continue
            value = str(prop.value).strip().rstrip(".").lower()
            if (method == "dmarc" and value == from_domain) or (
                method == "dkim" and _covers(value, from_domain)
            ):
                return True
    return False
