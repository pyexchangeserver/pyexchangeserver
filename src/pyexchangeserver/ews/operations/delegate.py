"""[MS-OXWSDLGM] delegate management: Add/Get/Remove/UpdateDelegate.

These operations manage the :class:`DelegateGrant` relationship and its per-folder
permission levels on the caller's *own* mailbox (the ``<m:Mailbox>`` must resolve
to the effective mailbox's owner). The per-delegate flags carried on the wire are
ViewPrivateItems and ReceiveCopiesOfMeetingMessages; the send-on-behalf /
impersonate admission bits are admin-only and preserved across a wire update.
Both flags are optional in ``t:DelegateUserType``: an UpdateDelegate that omits one leaves the
grant's value as it was (it used to reset it to false -- a partial update that named only a
folder permission level silently revoked ViewPrivateItems and meeting-message copies); AddDelegate,
which has nothing to keep, takes an omitted flag as false.

No MS-OXWSDLGM Interop suite ships, so these are pytest-gated. The responses are
built to the [MS-OXWSDLGM]-message.xsd sequence exactly — they are NOT the generic
operation_response/response_message wrapper (the DLGM schema has its own
BaseDelegateResponseMessageType shape), and element order is fixed:
UserId -> DelegatePermissions -> ReceiveCopiesOfMeetingMessages -> ViewPrivateItems;
GetDelegateResponse appends DeliverMeetingRequests after </ResponseMessages>;
RemoveDelegate's DelegateUser carries only UserId. ``DelegateUser`` itself is an ``m:`` element
(``m:DelegateUserResponseMessageType`` declares it in the messages namespace; only its CHILDREN are
``t:``), and ``m:ResponseMessages`` is omitted when empty (the schema wants at least one message).
"""

from __future__ import annotations

from xml.etree.ElementTree import Element
from xml.sax.saxutils import escape

from ...store import (
    SpecialFolder,
    clear_folder_permission,
    delegate_level,
    get_delegate,
    get_folder_permission,
    list_delegates,
    remove_delegate,
    role_for_delegate_level,
    set_delegate,
    set_folder_permission,
    user_by_address,
)
from ...store.models import User
from ...store.service import folder_by_role
from ..soap import first_child, local_name, response_head
from .base import EwsContext, operation

#: DLGM DelegatePermissions element -> our special folder, in schema order. The Journal
#: folder exists only once its owner has asked for it (m2-01) and is not delegable here, so
#: JournalFolderPermissionLevel is always ``None``.
_DELEGATE_FOLDERS: tuple[tuple[str, SpecialFolder | None], ...] = (
    ("CalendarFolderPermissionLevel", SpecialFolder.CALENDAR),
    ("TasksFolderPermissionLevel", SpecialFolder.TASKS),
    ("InboxFolderPermissionLevel", SpecialFolder.INBOX),
    ("ContactsFolderPermissionLevel", SpecialFolder.CONTACTS),
    ("NotesFolderPermissionLevel", SpecialFolder.NOTES),
    ("JournalFolderPermissionLevel", None),
)

#: [MS-OXWSDLGM] DeliverMeetingRequestsType.
_DELIVER_SCOPES = frozenset(
    {"DelegatesOnly", "DelegatesAndMe", "DelegatesAndSendInformationToMe", "NoForward"}
)


# --------------------------------------------------------------------------- #
# Request parsing
# --------------------------------------------------------------------------- #


def _child_text(element: Element | None, tag: str) -> str | None:
    if element is None:
        return None
    child = first_child(element, tag)
    return child.text.strip() if child is not None and child.text and child.text.strip() else None


def _grantor_mailbox(ctx: EwsContext):  # -> Mailbox | None
    """The ``<m:Mailbox>`` the request manages; must be the caller's own mailbox."""
    address = _child_text(first_child(ctx.request, "Mailbox"), "EmailAddress")
    if address is None:
        return None
    resolved = user_by_address(ctx.session, address)
    if resolved is None or resolved.id != ctx.mailbox.owner_user_id:
        return None
    return ctx.mailbox


def _flag(parent: Element | None, tag: str) -> bool | None:
    """An optional xs:boolean child: True/False, or None when the element is absent (or not a
    boolean), so the caller can keep what it already has."""
    text = (_child_text(parent, tag) or "").lower()
    if text in ("true", "1"):
        return True
    if text in ("false", "0"):
        return False
    return None


def _requested_addresses(ctx: EwsContext) -> set[str] | None:
    """The lowercased addresses named in ``<m:UserIds>``, or None when absent."""
    user_ids = first_child(ctx.request, "UserIds")
    if user_ids is None:
        return None
    addresses: set[str] = set()
    for user_id in user_ids:
        if local_name(user_id.tag) != "UserId":
            continue
        address = _child_text(user_id, "PrimarySmtpAddress")
        if address is not None:
            addresses.add(address.lower())
    return addresses


# --------------------------------------------------------------------------- #
# Response building (exact [MS-OXWSDLGM] element order)
# --------------------------------------------------------------------------- #


def _bool(value: bool) -> str:
    return "true" if value else "false"


def _user_id_xml(user: User) -> str:
    return (
        "<t:UserId>"
        f"<t:PrimarySmtpAddress>{escape(user.primary_address)}</t:PrimarySmtpAddress>"
        f"<t:DisplayName>{escape(user.display_name or user.primary_address)}</t:DisplayName>"
        "</t:UserId>"
    )


def _permissions_xml(ctx: EwsContext, grantee: str) -> str:
    parts = []
    for element_name, role_folder in _DELEGATE_FOLDERS:
        level = "None"
        if role_folder is not None:
            folder = folder_by_role(ctx.session, ctx.mailbox.id, role_folder)
            if folder is not None:
                level = delegate_level(get_folder_permission(ctx.session, folder, grantee))
        parts.append(f"<t:{element_name}>{level}</t:{element_name}>")
    return f"<t:DelegatePermissions>{''.join(parts)}</t:DelegatePermissions>"


def _delegate_user_xml(ctx: EwsContext, user: User, grant, *, permissions: bool = True) -> str:
    """One ``m:DelegateUser``; ``permissions`` False leaves out ``t:DelegatePermissions`` (a
    GetDelegate with ``IncludePermissions="false"``)."""
    return (
        "<m:DelegateUser>"
        f"{_user_id_xml(user)}"
        f"{_permissions_xml(ctx, user.primary_address.lower()) if permissions else ''}"
        f"<t:ReceiveCopiesOfMeetingMessages>{_bool(grant.receive_copies_of_meeting_messages)}"
        "</t:ReceiveCopiesOfMeetingMessages>"
        f"<t:ViewPrivateItems>{_bool(grant.view_private_items)}</t:ViewPrivateItems>"
        "</m:DelegateUser>"
    )


def _message(inner: str, response_class: str = "Success", code: str = "NoError") -> str:
    return (
        f'<m:DelegateUserResponseMessageType ResponseClass="{response_class}">'
        f"{response_head(response_class, code)}"
        f"{inner}"
        "</m:DelegateUserResponseMessageType>"
    )


def _response_messages(messages: list[str]) -> str:
    """``m:ResponseMessages`` -- or nothing: the element is optional, but when present it holds
    at least one message (ArrayOfDelegateUserResponseMessageType), so "none" omits it."""
    return f"<m:ResponseMessages>{''.join(messages)}</m:ResponseMessages>" if messages else ""


def _response(name: str, messages: list[str], *, response_class: str = "Success") -> str:
    code = "NoError" if response_class == "Success" else "ErrorAccessDenied"
    return (
        f'<m:{name}Response ResponseClass="{response_class}">'
        f"{response_head(response_class, code)}"
        f"{_response_messages(messages)}"
        f"</m:{name}Response>"
    )


# --------------------------------------------------------------------------- #
# Shared grant mutation (Add/Update)
# --------------------------------------------------------------------------- #


def _apply_folder_levels(ctx: EwsContext, delegate: User, permissions: Element) -> None:
    grantee = delegate.primary_address.lower()
    for element_name, role_folder in _DELEGATE_FOLDERS:
        if role_folder is None:
            continue
        level = _child_text(permissions, element_name)
        if level is None or level == "Custom":
            continue  # Custom has no single role — leave the concrete role in place
        folder = folder_by_role(ctx.session, ctx.mailbox.id, role_folder)
        if folder is not None:
            set_folder_permission(
                ctx.session, folder, role_for_delegate_level(level), grantee=grantee
            )


def _upsert_delegate(
    ctx: EwsContext, mailbox, delegate_user: Element, *, allow_existing: bool
) -> str:
    address = _child_text(first_child(delegate_user, "UserId"), "PrimarySmtpAddress")
    if address is None:
        return _message("", "Error", "ErrorDelegateValidationFailed")
    delegate = user_by_address(ctx.session, address)
    if delegate is None:
        return _message("", "Error", "ErrorDelegateNoUser")
    if delegate.id == mailbox.owner_user_id:
        return _message("", "Error", "ErrorDelegateCannotAddOwner")
    existing = get_delegate(ctx.session, mailbox.id, delegate.id)
    if existing is not None and not allow_existing:
        return _message("", "Error", "ErrorDelegateAlreadyExists")
    view_private = _flag(delegate_user, "ViewPrivateItems")
    receive_copies = _flag(delegate_user, "ReceiveCopiesOfMeetingMessages")
    grant = set_delegate(
        ctx.session,
        mailbox,
        delegate,
        # An omitted flag keeps the grant's value (UpdateDelegate); a new grant starts false.
        view_private_items=(
            view_private
            if view_private is not None
            else (existing.view_private_items if existing else False)
        ),
        receive_copies_of_meeting_messages=(
            receive_copies
            if receive_copies is not None
            else (existing.receive_copies_of_meeting_messages if existing else False)
        ),
        # Preserve the admin-only send/impersonate bits across a wire update.
        can_send_on_behalf=existing.can_send_on_behalf if existing else True,
        can_impersonate=existing.can_impersonate if existing else False,
    )
    permissions = first_child(delegate_user, "DelegatePermissions")
    if permissions is not None:
        _apply_folder_levels(ctx, delegate, permissions)
    return _message(_delegate_user_xml(ctx, delegate, grant))


def _apply_deliver_scope(ctx: EwsContext, mailbox) -> None:
    scope = _child_text(ctx.request, "DeliverMeetingRequests")
    if scope in _DELIVER_SCOPES:
        mailbox.deliver_meeting_requests = scope


def _add_or_update(ctx: EwsContext, name: str, *, allow_existing: bool) -> str:
    mailbox = _grantor_mailbox(ctx)
    if mailbox is None:
        return _response(name, [], response_class="Error")
    users = first_child(ctx.request, "DelegateUsers")
    messages = [
        _upsert_delegate(ctx, mailbox, du, allow_existing=allow_existing)
        for du in (users if users is not None else ())
        if local_name(du.tag) == "DelegateUser"
    ]
    _apply_deliver_scope(ctx, mailbox)
    return _response(name, messages)


# --------------------------------------------------------------------------- #
# Handlers
# --------------------------------------------------------------------------- #


@operation("AddDelegate")
def handle_add_delegate(ctx: EwsContext) -> str:
    return _add_or_update(ctx, "AddDelegate", allow_existing=False)


@operation("UpdateDelegate")
def handle_update_delegate(ctx: EwsContext) -> str:
    return _add_or_update(ctx, "UpdateDelegate", allow_existing=True)


@operation("GetDelegate")
def handle_get_delegate(ctx: EwsContext) -> str:
    mailbox = _grantor_mailbox(ctx)
    response_class = "Success"
    messages: list[str] = []
    # IncludePermissions="false" asks for the delegates without their folder permission levels.
    include_permissions = (ctx.request.get("IncludePermissions") or "true").lower() not in (
        "false",
        "0",
    )
    if mailbox is None:
        response_class = "Error"
    else:
        wanted = _requested_addresses(ctx)
        for grant in list_delegates(ctx.session, mailbox.id):
            delegate = ctx.session.get(User, grant.grantee_user_id)
            if delegate is None:
                continue
            if wanted is not None and delegate.primary_address.lower() not in wanted:
                continue
            messages.append(
                _message(_delegate_user_xml(ctx, delegate, grant, permissions=include_permissions))
            )
    scope = mailbox.deliver_meeting_requests if mailbox is not None else "DelegatesOnly"
    code = "NoError" if response_class == "Success" else "ErrorAccessDenied"
    # GetDelegateResponse appends DeliverMeetingRequests AFTER </m:ResponseMessages>. Exchange
    # leaves the element out for "NoForward" ([MS-OXWSDLGM] 3.1.4.2.3.1, product note 2).
    delivery = (
        ""
        if scope == "NoForward"
        else f"<m:DeliverMeetingRequests>{escape(scope)}</m:DeliverMeetingRequests>"
    )
    return (
        f'<m:GetDelegateResponse ResponseClass="{response_class}">'
        f"{response_head(response_class, code)}"
        f"{_response_messages(messages)}"
        f"{delivery}"
        "</m:GetDelegateResponse>"
    )


@operation("RemoveDelegate")
def handle_remove_delegate(ctx: EwsContext) -> str:
    mailbox = _grantor_mailbox(ctx)
    if mailbox is None:
        return _response("RemoveDelegate", [], response_class="Error")
    messages: list[str] = []
    for address in _requested_addresses(ctx) or set():
        delegate = user_by_address(ctx.session, address)
        if delegate is None:
            messages.append(_message("", "Error", "ErrorDelegateNoUser"))
            continue
        removed = remove_delegate(ctx.session, mailbox.id, delegate.id)
        # The delegate's access is the folder ACL rows AddDelegate/UpdateDelegate wrote: they go
        # in the same transaction, or the removed delegate keeps reading and changing the folders.
        grantee = delegate.primary_address.lower()
        for _name, role_folder in _DELEGATE_FOLDERS:
            if role_folder is None:
                continue
            folder = folder_by_role(ctx.session, mailbox.id, role_folder)
            if folder is not None:
                clear_folder_permission(ctx.session, folder, grantee)
        # RemoveDelegate's DelegateUser carries only the UserId.
        inner = f"<m:DelegateUser>{_user_id_xml(delegate)}</m:DelegateUser>"
        if removed:
            messages.append(_message(inner))
        else:
            messages.append(_message(inner, "Error", "ErrorDelegateNoUser"))
    return _response("RemoveDelegate", messages)
