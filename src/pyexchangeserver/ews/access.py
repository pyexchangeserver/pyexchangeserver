"""Cross-mailbox access resolution — the single authorization chokepoint.

Every EWS request has an authenticated *principal* and acts on an *effective
mailbox*. Today the store is single-owner, so the effective mailbox is always the
principal's own and :meth:`AccessContext.resolve` reduces to "the caller may only
touch their own mailbox". Phase 5 delegation grows :func:`build_access_context`
(to honor the ExchangeImpersonation SOAP header and prefetch the principal's
grants) and :meth:`AccessContext.resolve` (to consult those grants and per-folder
rights) without changing the id-resolution call sites that funnel through it.

Kept protocol-neutral — the signatures name only store models — so a future
MAPI surface can build its own :class:`AccessContext` and reuse the same
policy.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..content.headerguard import SMTP_POLICY, parse_bytes
from ..content.mime import format_address
from ..sendidentity import CallerIdentity, read_caller_identity
from ..store import DelegateGrant, Folder, Mailbox, User, user_by_address
from ..store.permissions import ACCESS_RIGHTS_ROLES, effective_folder_role
from .soap import RequestHeader


class Right(enum.Enum):
    """The access a call site intends to exercise on a resolved mailbox/folder."""

    READ = "read"
    WRITE = "write"


#: Folder-permission role rank (ascending capability). READ needs Reviewer or
#: better (AvailabilityOnly/LimitedDetails are free-busy-only, Contributor is
#: create-only — neither reads items); WRITE needs Author or better (create+edit).
_ROLE_RANK = {role: rank for rank, role in enumerate(ACCESS_RIGHTS_ROLES)}
_READ_MIN = _ROLE_RANK["Reviewer"]
_WRITE_MIN = _ROLE_RANK["Author"]


def _role_grants(role: str, right: Right) -> bool:
    rank = _ROLE_RANK.get(role, 0)
    return rank >= (_WRITE_MIN if right is Right.WRITE else _READ_MIN)


class ImpersonationDeniedError(Exception):
    """The caller asked to act as a mailbox they are not authorized to impersonate.

    Raised during request setup; the transport maps it to an
    ``ErrorImpersonateUserDenied`` response ([MS-OXWSCDATA]).
    """


class SendIdentityError(Exception):
    """A send asserted a From the caller neither owns nor may send on behalf of."""

    def __init__(self, requested_from: str) -> None:
        super().__init__(f"not authorized to send as {requested_from!r}")
        self.requested_from = requested_from


@dataclass(slots=True)
class AccessContext:
    """Per-request authority: who is acting, and on which mailbox.

    ``principal`` is the authenticated login; ``effective_mailbox`` is the mailbox
    the operation acts on — the principal's own, or an impersonated target when the
    request carried an authorized ExchangeImpersonation header. ``grants`` is the
    principal's prefetched delegate grants (grantor mailbox id -> grant).
    :meth:`resolve` is the one place cross-mailbox access is decided.
    """

    principal: User
    principal_mailbox: Mailbox
    effective_mailbox: Mailbox
    session: Session
    grants: dict[int, DelegateGrant] = field(default_factory=dict)

    def resolve(
        self,
        embedded_mailbox_id: int,
        right: Right = Right.READ,
        folder: Folder | None = None,
    ) -> Mailbox | None:
        """Return the target mailbox iff the principal may exercise ``right`` there.

        The single authorization chokepoint. Access to the effective mailbox (the
        caller's own, or the impersonated target — which already carries full
        rights) is always allowed. Otherwise this is the non-impersonated delegate
        path: a mailbox reached by a ``<t:Mailbox>``-targeted distinguished folder
        or by an opaque FolderId/ItemId that embeds another mailbox is authorized
        against ``folder``'s *effective* ACL role for the principal — the explicit
        entry on that folder or, inheriting Exchange's copy-to-subfolder rule, its
        nearest ancestor (:func:`effective_folder_role`). Reviewer+ grants READ,
        Author+ grants WRITE. No ``folder`` to check, or no granting role, ⇒
        ``None`` (mapped to Error*NotFound, no existence leak).
        """
        if embedded_mailbox_id == self.effective_mailbox.id:
            return self.effective_mailbox
        if folder is None:
            return None
        role = effective_folder_role(self.session, folder, self.principal.primary_address.lower())
        if not _role_grants(role, right):
            return None
        return self.session.get(Mailbox, embedded_mailbox_id)

    def can_view_private(self, mailbox_id: int) -> bool:
        """Whether the principal may see Private/Confidential items in ``mailbox_id``.

        Always yes for the principal's own mailbox and for an impersonated target
        (impersonation carries full owner rights). On the delegate path it is the
        grant's ``view_private_items`` flag ([MS-OXWSDLGM]); a mailbox with no grant
        (pure folder-ACL sharing) does not confer private visibility.
        """
        if mailbox_id in (self.principal_mailbox.id, self.effective_mailbox.id):
            return True
        grant = self.grants.get(mailbox_id)
        return grant.view_private_items if grant is not None else False

    def send_identity(self, requested_from: str | None) -> tuple[str, str | None]:
        """Resolve and authorize the (From, Sender) of an outbound message.

        This is the single validator of asserted originator identity — the point
        that closes the anti-spoof gap ([MS-ASCMD] 2.2.1.17): a From is accepted
        only when the caller owns it or holds a send-on-behalf grant on it.

        - Under impersonation (effective != principal's own) the request already
          acts wholly as the target owner: From = that owner, no Sender (send-as).
        - Otherwise From defaults to the caller's primary address; a From the caller
          owns (primary or alias) is kept as written (no Sender); a From naming another
          mailbox the caller holds a ``can_send_on_behalf`` grant on yields From = that
          owner, Sender = the caller (send-on-behalf); any other From raises
          :class:`SendIdentityError`.

        :class:`EwsSendIdentity` is this decision over facts read in advance (no session), for a
        send that prepares its message before its write transaction opens.
        """
        principal_address = self.principal.primary_address
        if self.effective_mailbox.id != self.principal_mailbox.id:
            return self.effective_mailbox.owner.primary_address, None
        if requested_from is None:
            return principal_address, None
        # Exactly one mailbox is judged, on its addr-spec alone; anything else is refused here.
        display_name, addr_spec = _single_mailbox(requested_from)
        from_user = user_by_address(self.session, addr_spec)
        if from_user is not None and from_user.id == self.principal.id:
            # Own primary address or an owned alias: it stays exactly as the client wrote it (an
            # alias is a send-as identity of its own -- the DKIM domain, the envelope sender and
            # the Sent copy all follow it), display name included.
            # Re-rendered from the parsed parts, never the client's raw string.
            return format_address(display_name, addr_spec), None
        if from_user is not None and from_user.mailbox is not None:
            grant = self.grants.get(from_user.mailbox.id)
            if grant is not None and grant.can_send_on_behalf:
                return from_user.mailbox.owner.primary_address, principal_address
        raise SendIdentityError(requested_from)


@dataclass(frozen=True, slots=True)
class EwsSendIdentity:
    """What :meth:`AccessContext.send_identity` asks about a request, as plain data: read once with
    a few indexed queries (:func:`read_send_identity`), it answers the same
    question with no session, so a send can be gated before its write transaction opens, and the
    transaction can read it again and learn whether the answer it holds still stands (two readings
    are equal exactly when nothing the gate asks has changed).

    ``caller`` is the authenticated principal (the addresses they own, and the owners they may
    send on behalf of); ``owner`` is the owner of the mailbox the request acts on: the same
    identity, unless ``impersonating`` (an ExchangeImpersonation header named another mailbox),
    when the request acts wholly as that owner.
    """

    caller: CallerIdentity
    owner: CallerIdentity
    impersonating: bool

    def send_identity(self, requested_from: str | None) -> tuple[str, str | None]:
        """:meth:`AccessContext.send_identity` over the facts read: the (From, Sender) of an
        outbound message, or :class:`SendIdentityError`."""
        if self.impersonating:
            return self.owner.primary_address, None
        caller = self.caller
        if requested_from is None:
            return caller.primary_address, None
        display_name, addr_spec = _single_mailbox(requested_from)
        if caller.owns(addr_spec):
            return format_address(display_name, addr_spec), None
        represented = caller.on_behalf_of(addr_spec)
        if represented is not None:
            return represented, caller.primary_address
        raise SendIdentityError(requested_from)


def read_send_identity(access: AccessContext) -> EwsSendIdentity:
    """Read what ``access.send_identity`` will ask, through ``access.session``: no write."""
    caller = read_caller_identity(access.session, access.principal)
    if access.effective_mailbox.id == access.principal_mailbox.id:
        return EwsSendIdentity(caller, caller, impersonating=False)
    owner = read_caller_identity(access.session, access.effective_mailbox.owner)
    return EwsSendIdentity(caller, owner, impersonating=True)


def _single_mailbox(requested: str) -> tuple[str, str]:
    """The (display name, addr-spec) of a From that names EXACTLY ONE plain mailbox.

    Refuses (:class:`SendIdentityError`) an empty value, several mailboxes, a group, an address
    with parse defects, a missing addr-spec, and any CR/LF/NUL -- whatever the stdlib's
    ``parseaddr`` happens to make of it.
    """
    if not requested.strip() or any(c in requested for c in "\r\n\x00"):
        raise SendIdentityError(requested)
    header = parse_bytes(
        b"From: " + requested.encode("utf-8", "replace") + b"\r\n\r\n", SMTP_POLICY
    )["From"]
    if header is None:
        raise SendIdentityError(requested)
    groups = header.groups
    if header.defects or len(groups) != 1 or groups[0].display_name is not None:
        raise SendIdentityError(requested)
    addresses = groups[0].addresses
    if len(addresses) != 1 or not addresses[0].addr_spec or not addresses[0].domain:
        raise SendIdentityError(requested)
    return addresses[0].display_name, addresses[0].addr_spec


def _mailbox_for_address(session: Session, address: str) -> Mailbox | None:
    user = user_by_address(session, address)
    return user.mailbox if user is not None else None


def build_access_context(
    session: Session,
    principal: User,
    principal_mailbox: Mailbox,
    header: RequestHeader,
) -> AccessContext:
    """Assemble the request's access context, honoring ExchangeImpersonation.

    The effective mailbox is the principal's own unless the request carries an
    ExchangeImpersonation header naming another mailbox the principal holds a
    ``can_impersonate`` grant on — then the whole request runs against that
    target. A header naming an unresolvable or unauthorized mailbox raises
    :class:`ImpersonationDeniedError`.
    """
    grants = {
        grant.grantor_mailbox_id: grant
        for grant in session.scalars(
            select(DelegateGrant).where(DelegateGrant.grantee_user_id == principal.id)
        )
    }
    effective = principal_mailbox
    address = header.impersonated_address
    if address is not None:
        target = _mailbox_for_address(session, address)
        if target is None:
            raise ImpersonationDeniedError(f"no mailbox for {address!r}")
        if target.id != principal_mailbox.id:
            grant = grants.get(target.id)
            if grant is None or not grant.can_impersonate:
                raise ImpersonationDeniedError(
                    f"{principal.primary_address} may not impersonate {address!r}"
                )
        effective = target
    return AccessContext(
        principal=principal,
        principal_mailbox=principal_mailbox,
        effective_mailbox=effective,
        session=session,
        grants=grants,
    )
