"""The send-identity gate as a decision over facts.

Every surface that submits a client's message lets it say who it is from, and none is believed
(``smtp.submission.enforce_send_identity``, the one gate of EAS ComposeMail, authenticated SMTP and
the web): a From the caller owns passes, a From the caller holds a ``can_send_on_behalf`` grant on
passes with the caller as Sender, anything else is rewritten to the caller's primary address, and a
Sender survives only when it is plainly the caller's. Decided where the message is read, that took
a database look-up for each address, inside the request's write transaction.

This module splits the gate into what needs the database and what does not, so that a send can
prepare its message before it opens a write transaction:

* :func:`read_caller_identity` reads, in a few indexed queries, everything the decision will ask
  about the caller: who they are, the addresses they own and the ones they may send on behalf of
  (:class:`CallerIdentity`, plain data, comparable with ``==``: a commit that reads it again learns
  whether the decision it holds still stands);
* :func:`read_identity_headers` reads the From and Sender of a message from its header block alone
  (:class:`IdentityHeaders`);
* :func:`decide_send_identity` is pure: the two facts in, what has to change out
  (:class:`IdentityDecision`);
* :func:`apply_send_identity` writes the decision into the header block, and only when a header
  changes (the body keeps its bytes, and a message that passes is returned as it is: a DKIM
  signature over it survives);
* :func:`gate_send_identity` is those three, for bytes and a caller identity: no session.

:func:`aligned_envelope_sender` is the same idea for the envelope sender of bytes that have passed
the gate.

This module imports only ``store`` and ``content``, so every path (EAS, EWS, the web, SMTP) can
share it. Addresses are matched exactly as :func:`pyexchangeserver.store.user_by_address` matches
them: the address lower-cased by Python against the stored one lower-cased by SQLite (``lower()``
there changes ASCII letters only), the primary address before any alias.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .content.headeredit import edit_headers
from .content.headerguard import SMTP_POLICY, has_header, header_addresses, parse_bytes
from .content.mime import defang_headers, header_section, straighten_headers
from .mailaddr import fold_address
from .store import DelegateGrant, Mailbox, User, UserAddress


@dataclass(frozen=True, slots=True)
class CallerIdentity:
    """Who a caller is, as far as the send-identity gate asks (:func:`read_caller_identity`).

    ``owned`` is every address that :func:`~pyexchangeserver.store.user_by_address` resolves to the
    caller (the primary address and each alias), folded the way that look-up compares them
    (:func:`~pyexchangeserver.mailaddr.fold_address`: ASCII letters only, a domain as its A-label).
    ``on_behalf`` has one ``(address, primary address of its owner)`` pair, sorted, for every
    address of every mailbox owner who has given the caller a ``can_send_on_behalf`` grant; the
    address is lower-cased as ``owned`` is, the primary address is as stored. Plain, immutable
    data: two readings are equal exactly when the gate would decide the same on both.
    """

    user_id: int
    primary_address: str
    owned: frozenset[str]
    on_behalf: tuple[tuple[str, str], ...]

    def owns(self, address: str) -> bool:
        """Whether ``address`` (any case) is one of the caller's own addresses."""
        return fold_address(address) in self.owned

    def on_behalf_of(self, address: str) -> str | None:
        """The primary address of the mailbox owner whose address ``address`` (any case) is and
        who has let the caller send on their behalf, else None."""
        key = fold_address(address)
        return next((primary for known, primary in self.on_behalf if known == key), None)


def _resolvable_addresses(session: Session, user_ids: list[int]) -> dict[int, set[str]]:
    """For each user id, the addresses :func:`~pyexchangeserver.store.user_by_address` resolves to
    that user, lower-cased by SQLite as the look-up compares them.

    That look-up tries the primary addresses first and only then the aliases, so an alias that is
    also another user's primary address resolves to the other user, and is not the alias holder's
    here either (the add-alias check keeps this from happening; a gate that rests on it should not
    depend on that).
    """
    found: dict[int, set[str]] = {user_id: set() for user_id in user_ids}
    if not user_ids:
        return found
    for user_id, address in session.execute(
        select(User.id, func.lower(User.primary_address)).where(User.id.in_(user_ids))
    ):
        found[user_id].add(address)
    aliases = session.execute(
        select(UserAddress.user_id, func.lower(UserAddress.address)).where(
            UserAddress.user_id.in_(user_ids)
        )
    ).all()
    if aliases:
        primaries: dict[str, set[int]] = {}
        for user_id, address in session.execute(
            select(User.id, func.lower(User.primary_address)).where(
                func.lower(User.primary_address).in_(sorted({address for _, address in aliases}))
            )
        ):
            primaries.setdefault(address, set()).add(user_id)
        for user_id, address in aliases:
            if primaries.get(address, set()) <= {user_id}:
                found[user_id].add(address)
    return found


def read_caller_identity(session: Session, caller: User) -> CallerIdentity:
    """Read what the gate will ask about ``caller``: a few indexed queries, no write.

    ``caller`` is the authenticated user. The grants are the :class:`DelegateGrant` rows whose
    grantee is the caller and that carry ``can_send_on_behalf``; each names the grantor's mailbox,
    whose owner's addresses are the ones the caller may send on behalf of.
    """
    grantors = session.execute(
        select(User.id, User.primary_address)
        .join(Mailbox, Mailbox.owner_user_id == User.id)
        .join(DelegateGrant, DelegateGrant.grantor_mailbox_id == Mailbox.id)
        .where(
            DelegateGrant.grantee_user_id == caller.id,
            DelegateGrant.can_send_on_behalf.is_(True),
        )
    ).all()
    addresses = _resolvable_addresses(session, [caller.id, *(user_id for user_id, _ in grantors)])
    on_behalf = sorted(
        {
            (address, primary_address)
            for user_id, primary_address in grantors
            for address in addresses[user_id]
        }
    )
    return CallerIdentity(
        user_id=caller.id,
        primary_address=caller.primary_address,
        owned=frozenset(addresses[caller.id]),
        on_behalf=tuple(on_behalf),
    )


@dataclass(frozen=True, slots=True)
class IdentityHeaders:
    """What a message's header block says about who sent it: the addresses of its ``From`` and
    ``Sender`` fields (:func:`~pyexchangeserver.content.headerguard.header_addresses`: a field that
    is not plainly one clean mailbox reads as one address that nobody has) and whether it has a
    ``Sender`` field at all, readable or not."""

    from_addresses: tuple[str, ...]
    sender_addresses: tuple[str, ...]
    has_sender: bool


def read_identity_headers(raw: bytes) -> IdentityHeaders:
    """The From and Sender of ``raw``, read from its header block alone.

    A whole-message parse would decode every attachment to read two headers (a megabytes-long
    message, parsed for nothing). The block runs at least to where the parser ends the headers
    (:func:`~pyexchangeserver.content.mime.header_section`), so the fields are the ones a whole
    parse reads. ``raw`` should have been through
    :func:`~pyexchangeserver.content.mime.defang_headers` (:func:`gate_send_identity` does it).
    """
    message = parse_bytes(header_section(raw), SMTP_POLICY)
    return IdentityHeaders(
        from_addresses=tuple(header_addresses(message, "From")),
        sender_addresses=tuple(header_addresses(message, "Sender")),
        has_sender=has_header(message, "Sender"),
    )


@dataclass(frozen=True, slots=True)
class IdentityDecision:
    """What the gate does to a message: ``new_from`` and ``new_sender`` are the values to write
    (None: leave the header as it is, or write none), ``drop_sender`` removes the Sender field."""

    new_from: str | None
    new_sender: str | None
    drop_sender: bool

    @property
    def changes_headers(self) -> bool:
        return self.new_from is not None or self.new_sender is not None or self.drop_sender


def decide_send_identity(identity: CallerIdentity, headers: IdentityHeaders) -> IdentityDecision:
    """The gate's decision, from the caller's identity and the message's From and Sender. Pure.

    - a From the caller owns passes untouched, keeping the client's display name and chosen alias;
    - a From naming a mailbox the caller may send on behalf of passes, with the Sender forced to the
      caller (the send-on-behalf shape, From=owner and Sender=delegate, [MS-OXWSDLGM]);
    - any other From (none, unknown, another user's without a grant, or several mailboxes) is
      rewritten to the caller's primary address: a rewrite rather than a rejection, because
      ComposeMail has no send-as-denied Status and an authenticated SMTP client would re-queue a
      refused message on every retry;
    - a Sender survives only when it is exactly one address and that is the caller's. One that is
      there but names nobody readable is as forged as one naming a stranger.
    """
    from_address = headers.from_addresses[0] if len(headers.from_addresses) == 1 else None
    owns_from = from_address is not None and identity.owns(from_address)
    on_behalf = (
        from_address is not None
        and not owns_from
        and identity.on_behalf_of(from_address) is not None
    )
    sender_is_caller = len(headers.sender_addresses) == 1 and identity.owns(
        headers.sender_addresses[0]
    )
    return IdentityDecision(
        new_from=None if owns_from or on_behalf else identity.primary_address,
        new_sender=identity.primary_address if on_behalf and not sender_is_caller else None,
        drop_sender=headers.has_sender and not sender_is_caller,
    )


def apply_send_identity(raw: bytes, decision: IdentityDecision) -> bytes:
    """``raw`` with ``decision`` written into its headers: byte-identical when nothing changes.

    What changes is the header block, and only the From and the Sender in it: the ones the decision
    removes go, the ones it sets are written last (as the SMTP policy folds each), and every other
    field and the whole body keep their bytes (:func:`~pyexchangeserver.content.headeredit.
    edit_headers`; the body's line ends become CRLF when they were not). The message is not parsed
    whole, and the already-authorized path returns ``raw`` itself.
    """
    if not decision.changes_headers:
        return raw
    remove: list[str] = []
    add: list[tuple[str, str]] = []
    if decision.new_from is not None:
        remove.append("From")
        add.append(("From", decision.new_from))
    if decision.new_sender is not None or decision.drop_sender:
        remove.append("Sender")
        if decision.new_sender is not None:
            add.append(("Sender", decision.new_sender))
    return edit_headers(raw, remove=remove, add=add)


def gate_send_identity(identity: CallerIdentity, raw: bytes) -> bytes:
    """``raw`` made to say who ``identity`` may be: no session, so a send can do it before its
    write transaction (:func:`~pyexchangeserver.smtp.submission.enforce_send_identity` is this,
    with the identity read from the database).

    The header block is read as the parser reads it, which is how the people the message is sent
    to read it: a field in the obsolete syntax (``From : x``) is first written in the current one
    (:func:`~pyexchangeserver.content.mime.straighten_headers`), or the gate would pass the From it
    reads and the recipient's client would show the one it does not. The doors do it before they
    read anything; a message that reaches the gate otherwise, a
    stored draft, is made so here."""
    # (see :func:`~pyexchangeserver.content.mime.defang_headers` and ``straighten_headers``. The
    # header blocks are written first: ``defang_headers`` reads the block the parser reads, and a
    # field in the obsolete syntax with a word in it is a field of the block only once written)
    raw = defang_headers(straighten_headers(raw))
    return apply_send_identity(raw, decide_send_identity(identity, read_identity_headers(raw)))


def gate_changes_headers(identity: CallerIdentity, raw: bytes) -> bool:
    """Whether :func:`gate_send_identity` would write a From or a Sender into the header block of
    ``raw``, or take one out: its decision alone, made without a copy of the message (but for one
    whose header block holds an encoded word that decodes to a line break, which
    :func:`~pyexchangeserver.content.mime.defang_headers` rewrites, or a field in the obsolete
    syntax, which :func:`~pyexchangeserver.content.mime.straighten_headers` writes in the current
    one, as the gate would: the white space that goes is no field the gate writes). A caller that
    would have a header edit of its own come before the gate's (the gate writes its fields last)
    asks this first, and leaves the gate to run on the message as it is when the answer is no. Such
    a caller has the message straightened first (the doors do it), or
    its own edit would meet the line that the parser takes for the end of the header block."""
    raw = defang_headers(straighten_headers(raw))
    return decide_send_identity(identity, read_identity_headers(raw)).changes_headers


def aligned_envelope_sender(identity: CallerIdentity, raw_mime: bytes) -> str:
    """The envelope sender of ``raw_mime`` sent from the mailbox of ``identity``'s owner, for bytes
    that have been through :func:`gate_send_identity` with that identity.

    The message's own From when the caller owns it (so that SPF and DKIM can align with an alias
    on another domain), else the caller's primary address. It is what
    :func:`~pyexchangeserver.smtp.submission.resolve_envelope_sender` makes of the same bytes, with
    no database: after the gate a Sender is absent or the caller's own, so the one case that
    function leaves to the primary address besides a From that is not the caller's, a Sender that
    names someone else, cannot arise; and the mailbox owner is the caller. Bytes that have not
    passed the gate (a rule's forward, a mailbox other than the caller's) are for that function.
    """
    from_addresses = read_identity_headers(raw_mime).from_addresses
    if len(from_addresses) == 1 and identity.owns(from_addresses[0]):
        return from_addresses[0]
    return identity.primary_address
