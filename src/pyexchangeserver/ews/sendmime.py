"""EWS submit-path originator enforcement — the anti-spoof gate on raw MIME.

CreateItem (SendOnly / SendAndSaveCopy) and SendItem relay client-supplied
RFC 5322 bytes — a t:MimeContent body, or a stored draft's ``mime_blob`` — to
the submission pipeline. Those bytes carry their own From/Sender headers, so
(unlike the structured t:Message compose path, which runs
:meth:`AccessContext.send_identity` as it builds the message) they would let an
authenticated caller assert any From: an EWS spoof hole the EAS surface already
closed ([MS-ASCMD] 2.2.1.17). This routes the raw bytes through the same
validator, the single place the EWS submit surfaces decide asserted identity.

EWS carries a dedicated send-as-denied fault, so a forged From is REJECTED
(``SendIdentityError`` -> ErrorSendAsDenied, [MS-OXWSCDATA]) rather than
silently rewritten as the EAS ComposeMail surface does. An absent From is
stamped with the caller's authorized identity, and an authorized send-on-behalf
From keeps From=owner with Sender=caller — exactly the
:meth:`AccessContext.send_identity` contract. An already-authorized message
returns byte-identical (its header block is changed only when a header must actually change),
so a legitimate same-identity send — what the MS-OXWSCORE Interop cases exercise
— is never disturbed.

The gate is split the way the EAS and SMTP one is
(:mod:`pyexchangeserver.sendidentity`), so that a send can run it before its write transaction
opens: the From and Sender are read from the header block alone
(:func:`~pyexchangeserver.sendidentity.read_identity_headers`), :func:`decide_send_identity` is a
pure decision over an :class:`~pyexchangeserver.ews.access.EwsSendIdentity` read in advance, and
:func:`~pyexchangeserver.sendidentity.apply_send_identity` changes the header block, and only when a
header has to change. :func:`gate_send_identity` is those three with no session;
:func:`enforce_send_identity` reads the identity from an :class:`AccessContext` first.
"""

from __future__ import annotations

from ..content.headerguard import UNREADABLE_ADDRESS
from ..content.mime import defang_headers, straighten_headers
from ..sendidentity import (
    IdentityDecision,
    IdentityHeaders,
    aligned_envelope_sender,
    apply_send_identity,
    read_identity_headers,
)
from .access import AccessContext, EwsSendIdentity, SendIdentityError, read_send_identity


def decide_send_identity(identity: EwsSendIdentity, headers: IdentityHeaders) -> IdentityDecision:
    """The gate's decision, from the request's send identity and the message's From and Sender.
    Pure; raises :class:`SendIdentityError` where the gate refuses.

    Resolves the asserted From through :meth:`EwsSendIdentity.send_identity` — the
    impersonation- and delegation-aware validator:

    - a From the caller owns (own address/alias, or the impersonated target under
      an ExchangeImpersonation grant) passes; the message relays byte-identical
      when the header already spells the resolved identity;
    - an absent From is stamped with the resolved identity;
    - a From naming a mailbox the caller holds a ``can_send_on_behalf`` grant on
      passes with From=owner and Sender forced to the caller (send-on-behalf,
      [MS-OXWSDLGM]);
    - any other From — another mailbox without a grant, or a multi-mailbox From
      group the caller cannot own — raises :class:`SendIdentityError`, which the
      operation maps to ErrorSendAsDenied.
    """
    from_addresses = list(headers.from_addresses)
    # A From the reader could not vouch for is never the caller's: it is replaced (an absent From
    # is stamped), and beside a readable one it is a second, unproven originator.
    unreadable_from = UNREADABLE_ADDRESS in from_addresses
    readable_from = [address for address in from_addresses if address != UNREADABLE_ADDRESS]
    # A From that lists several mailboxes has no single asserted originator the
    # caller could own; it is a spoof shape, refused like any unauthorized From.
    if len(readable_from) > 1 or (readable_from and unreadable_from):
        raise SendIdentityError(", ".join(readable_from))
    requested_from = readable_from[0] if readable_from else None
    from_address, sender_address = identity.send_identity(requested_from)

    from_unchanged = (
        requested_from is not None
        and not unreadable_from
        and requested_from.casefold() == from_address.casefold()
    )
    if sender_address is None:
        # (any Sender field goes, readable or not: only the caller's own identity is vouched for)
        sender_unchanged = not headers.has_sender
    else:
        sender_unchanged = (
            len(headers.sender_addresses) == 1
            and headers.sender_addresses[0].casefold() == sender_address.casefold()
        )
    return IdentityDecision(
        new_from=None if from_unchanged else from_address,
        new_sender=None if sender_unchanged else sender_address,
        drop_sender=sender_address is None and not sender_unchanged,
    )


def gate_send_identity(identity: EwsSendIdentity, raw: bytes) -> bytes:
    """``raw`` made to say who ``identity`` may send as, or :class:`SendIdentityError`: no session,
    so a send can do it before its write transaction. Byte-identical unless a header changes."""
    # The header blocks are written as the parser and the recipients' clients read them first
    # (a field in the obsolete syntax, ``From : x``). Then a
    # header word that decodes to a line break (RFC 2047 =0D=0A) is read as a space, so the
    # headers below parse and a rewrite below cannot write a line break back; bytes that had none
    # are returned exactly as they came.
    raw = defang_headers(straighten_headers(raw))
    return apply_send_identity(raw, decide_send_identity(identity, read_identity_headers(raw)))


def envelope_sender(identity: EwsSendIdentity, raw: bytes) -> str:
    """The envelope sender of ``raw`` sent from the mailbox the request acts on, for bytes that
    have been through :func:`gate_send_identity` with ``identity``: what
    :func:`~pyexchangeserver.smtp.submission.resolve_envelope_sender` makes of the same bytes and
    that mailbox, with no database (see
    :func:`~pyexchangeserver.sendidentity.aligned_envelope_sender`; after this gate a Sender is
    absent or the caller's own, and a From is the owner's, the caller's or the represented
    owner's)."""
    return aligned_envelope_sender(identity.owner, raw)


def enforce_send_identity(access: AccessContext, raw: bytes) -> bytes:
    """Validate/normalize raw MIME's From/Sender against :class:`AccessContext`
    (:func:`gate_send_identity` with the identity read from ``access.session``).

    SendItem and UpdateItem send a stored draft through this. See :func:`decide_send_identity` for
    what the gate allows and refuses.
    """
    return gate_send_identity(read_send_identity(access), raw)
