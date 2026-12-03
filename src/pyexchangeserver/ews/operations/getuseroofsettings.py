"""GetUserOofSettings ([MS-OXWOOF] §3.1.4.1) — read Out-of-Office settings.

Reads the shared :class:`~pyexchangeserver.store.OofSettings` row (the same one
EAS Settings/Oof serves), defaulting to a disabled configuration when the user
has never set OOF. The store's lowercase state/audience values are the EWS
enumeration names decapitalized, so the wire mapping is a capitalization.
t:Duration is emitted only when both bounds are stored — an empty xs:dateTime
would be invalid, and a Disabled/Enabled state carries no schedule.

Like GetUserAvailability, the request root on the wire is
``m:GetUserOofSettingsRequest`` and the response carries one bare
``m:ResponseMessage`` (no ``m:ResponseMessages`` batch) — the OOF protocol
predates the common response-message pattern. The addressed mailbox must be the
authenticated user's own (there are no delegate rights): a t:Mailbox/t:Address
naming anyone else fails with ErrorAccessDenied, and an absent one means the
caller. m:AllowExternalOof is the fixed policy value "All" — the server never
restricts external replies.
"""

from __future__ import annotations

from datetime import UTC, datetime
from xml.etree.ElementTree import Element
from xml.sax.saxutils import escape

from ...content import timefmt
from ...content.textconv import text_to_html
from ...store import OofSettings, OofState, User
from ..soap import first_child, response_head
from .base import EwsContext, operation


def oof_response_message(response_class: str, response_code: str) -> str:
    """The bare ``m:ResponseMessage`` both OOF responses carry (an Error with its MessageText)."""
    head = response_head(response_class, response_code)
    return f'<m:ResponseMessage ResponseClass="{response_class}">{head}</m:ResponseMessage>'


def requested_address(request: Element) -> str | None:
    """The t:Mailbox/t:Address text, or None when absent/empty."""
    mailbox = first_child(request, "Mailbox")
    if mailbox is None:
        return None
    address = first_child(mailbox, "Address")
    if address is None or address.text is None:
        return None
    return address.text.strip() or None


def is_own_address(user: User, address: str) -> bool:
    """Whether ``address`` is the user's primary address or one of their aliases."""
    needle = address.casefold()
    if needle == user.primary_address.casefold():
        return True
    return any(alias.address.casefold() == needle for alias in user.addresses)


def _xs_datetime(value: datetime) -> str:
    """ISO 8601 UTC with the ``Z`` designator, the xs:dateTime form EWS emits."""
    return timefmt.strftime(value.astimezone(UTC), "%Y-%m-%dT%H:%M:%SZ")


def _html_reply(reply: str, stored_type: str) -> str:
    """A stored reply as the HTML ``t:Message`` carries ([MS-OXWOOF]: the message is HTML).

    EAS Settings/Oof stores what the phone sent -- plain text unless it asked for HTML -- and an
    EWS client renders the message as HTML, which would run every line together; so plain text is
    converted (escaped, line breaks kept) and HTML is passed through. Nothing is wrapped around an
    empty reply.
    """
    if not reply or stored_type.upper() == "HTML":
        return reply
    return text_to_html(reply)


def _oof_settings_xml(settings: OofSettings | None) -> str:
    """The ``t:OofSettings`` block for a stored row (None = never configured).

    ``t:OofSettings`` is a TYPES-namespace element ([MS-OXWOOF] 7.2: ``ref="t:OofSettings"``, and
    the specification's example puts it in the types namespace); it was written as ``m:`` and so
    never found by a client reading by namespace.

    ``state``/``external_audience`` are the EWS enumeration names decapitalized
    (and :class:`OofState` is a StrEnum), so ``str.capitalize`` is the whole
    wire mapping — it also works when SQLAlchemy hands back the raw column
    string rather than the enum member.
    """
    state = settings.state if settings else OofState.DISABLED
    audience = settings.external_audience if settings else "all"
    duration = ""
    if settings and settings.start_utc and settings.end_utc:
        duration = (
            "<t:Duration>"
            f"<t:StartTime>{_xs_datetime(settings.start_utc)}</t:StartTime>"
            f"<t:EndTime>{_xs_datetime(settings.end_utc)}</t:EndTime>"
            "</t:Duration>"
        )
    internal = escape(
        _html_reply(settings.internal_reply, settings.internal_body_type) if settings else ""
    )
    external = escape(
        _html_reply(settings.external_reply, settings.external_body_type) if settings else ""
    )
    return (
        "<t:OofSettings>"
        f"<t:OofState>{state.capitalize()}</t:OofState>"
        f"<t:ExternalAudience>{audience.capitalize()}</t:ExternalAudience>"
        f"{duration}"
        f"<t:InternalReply><t:Message>{internal}</t:Message></t:InternalReply>"
        f"<t:ExternalReply><t:Message>{external}</t:Message></t:ExternalReply>"
        "</t:OofSettings>"
    )


@operation("GetUserOofSettingsRequest")
def handle_get_user_oof_settings(ctx: EwsContext) -> str:
    address = requested_address(ctx.request)
    if address is not None and not is_own_address(ctx.user, address):
        message = oof_response_message("Error", "ErrorAccessDenied")
        return f"<m:GetUserOofSettingsResponse>{message}</m:GetUserOofSettingsResponse>"
    settings = ctx.session.get(OofSettings, ctx.user.id)
    return (
        "<m:GetUserOofSettingsResponse>"
        f"{oof_response_message('Success', 'NoError')}"
        f"{_oof_settings_xml(settings)}"
        "<m:AllowExternalOof>All</m:AllowExternalOof>"
        "</m:GetUserOofSettingsResponse>"
    )
