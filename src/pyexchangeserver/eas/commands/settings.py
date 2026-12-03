"""Settings ([MS-ASCMD] 2.2.1.18) — get/set device and account properties.

Handles the properties Apple clients exercise at setup — DeviceInformation
(Set, stored on the device partnership), UserInformation (Get, returns the
account's SMTP addresses) — plus the full Oof property over the store's
:class:`OofSettings` row shared with EWS Get/SetUserOofSettings:

- Oof Set applies only the audiences named by the request's OofMessage
  elements; each message fully replaces that audience's reply (an absent
  ReplyMessage clears it). The two external audiences share one reply per
  Exchange's model, so differing external replies in one Set draw the
  property Status 6 (conflicting arguments), and an invalid BodyType draws
  Status 5 (MS-ASCMD S16_TC11/TC12).
- StartTime/EndTime must come as a pair; one without the other is property
  Status 2 ([MS-ASCMD] R2272/R3992).
- Oof Get always returns the three audience OofMessages, honoring the
  requested BodyType, with Enabled reported as stored-flag AND OofState on
  (so disabling OOF reads back Enabled 0 everywhere, as the suite's cleanup
  expects).

A DevicePassword Set without a password is a protocol error: global Status 2
and no property responses at all ([MS-ASCMD] R483, S16_TC02); a password over
255 characters is the property Status 5 (S16_TC16). Unknown properties are
acknowledged with Status 1 so a client is never left with a hard error.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from ...content import timefmt
from ...content.textconv import html_to_text, text_to_html
from ...oof import UNSET, parse_xs_datetime, save_oof_settings
from ...store import OofSettings, OofState
from ..wbxml import Element
from .base import EasContext, command

NS = "Settings"
RM_NS = "RightsManagement"

_BODY_TYPES = ("TEXT", "HTML")
#: (request flag tag, OofSettings audience key) in response order.
_AUDIENCES = (
    ("AppliesToInternal", "internal"),
    ("AppliesToExternalKnown", "known"),
    ("AppliesToExternalUnknown", "unknown"),
)

_STATE_TO_WIRE = {OofState.DISABLED: "0", OofState.ENABLED: "1", OofState.SCHEDULED: "2"}
_WIRE_TO_STATE = {wire: state for state, wire in _STATE_TO_WIRE.items()}


def _device_information(ctx: EasContext, request_prop: Element, response: Element) -> None:
    container = request_prop.find("Set") or request_prop
    info = {c.tag: c.text for c in container.children if c.text is not None}
    if info:
        ctx.device.device_info = json.dumps(info)
    result = response.add(Element(NS, "DeviceInformation"))
    result.add(Element(NS, "Status", text="1"))


def _device_password(_ctx: EasContext, request_prop: Element, response: Element) -> None:
    # The empty-Set protocol error is rejected globally before handlers run,
    # so here the password is present; over 255 characters it exceeds the
    # Settings.xsd Password bound -> property Status 5 ([MS-ASCMD] R4400).
    set_node = request_prop.find("Set")
    assert set_node is not None
    password = _child_text(set_node, "Password")
    assert password is not None
    result = response.add(Element(NS, "DevicePassword"))
    result.add(Element(NS, "Status", text="5" if len(password) > 255 else "1"))


def _user_information(ctx: EasContext, _request_prop: Element, response: Element) -> None:
    # Get > Accounts > Account > EmailAddresses, with PrimarySmtpAddress the
    # LAST child of EmailAddresses (Settings.xsd sequence: SMTPAddress* then
    # PrimarySmtpAddress?). PrimarySmtpAddress under Account is schema-invalid,
    # and Exchange never returns AccountId / AccountName / UserDisplayName /
    # SendDisabled ([MS-ASCMD] R5898/R5901/R5915/R5905).
    result = response.add(Element(NS, "UserInformation"))
    result.add(Element(NS, "Status", text="1"))
    get = result.add(Element(NS, "Get"))
    accounts = get.add(Element(NS, "Accounts"))
    account = accounts.add(Element(NS, "Account"))
    addresses = account.add(Element(NS, "EmailAddresses"))
    addresses.add(Element(NS, "SMTPAddress", text=ctx.user.primary_address))
    for alias in ctx.user.addresses:
        addresses.add(Element(NS, "SMTPAddress", text=alias.address))
    addresses.add(Element(NS, "PrimarySmtpAddress", text=ctx.user.primary_address))


# --------------------------------------------------------------------------- #
# Oof
# --------------------------------------------------------------------------- #


def _child_text(element: Element, tag: str) -> str | None:
    child = element.find(tag)
    return None if child is None else child.text


_parse_wire_datetime = parse_xs_datetime  # the shared parser (kept under its old name)


def _wire_datetime(value: datetime) -> str:
    return timefmt.strftime(value.astimezone(UTC), "%Y-%m-%dT%H:%M:%S.000Z")


def _convert_reply(reply: str, stored_type: str, requested_type: str) -> str:
    """Render a stored reply in the Get request's BodyType."""
    if stored_type == requested_type:
        return reply
    if requested_type == "TEXT":  # HTML -> TEXT: the one converter every body surface uses
        return html_to_text(reply)
    return text_to_html(reply, document=False)  # TEXT -> HTML: escaped, line breaks kept


def _audience_enabled(settings: OofSettings | None, audience: str) -> bool:
    """The stored per-audience flag, before the OofState gate."""
    if settings is None:
        return audience != "internal"  # mirrors the column defaults
    if audience == "internal":
        return settings.internal_enabled
    if audience == "known":
        return settings.external_audience != "none"
    return settings.external_audience == "all"


def _oof_get(ctx: EasContext, request_prop: Element, result: Element) -> None:
    get_node = request_prop.find("Get") or request_prop  # bare <Oof/> reads as a Get
    requested_type = (_child_text(get_node, "BodyType") or "TEXT").upper()
    if requested_type not in _BODY_TYPES:
        result.add(Element(NS, "Status", text="5"))
        return
    settings = ctx.session.get(OofSettings, ctx.user.id)
    state = settings.state if settings else OofState.DISABLED

    result.add(Element(NS, "Status", text="1"))
    get = result.add(Element(NS, "Get"))
    # SettingsResponse.xsd sequence: OofState, StartTime?, EndTime?, OofMessage{0,3}.
    get.add(Element(NS, "OofState", text=_STATE_TO_WIRE[state]))
    if state == OofState.SCHEDULED and settings and settings.start_utc and settings.end_utc:
        get.add(Element(NS, "StartTime", text=_wire_datetime(settings.start_utc)))
        get.add(Element(NS, "EndTime", text=_wire_datetime(settings.end_utc)))
    for flag_tag, audience in _AUDIENCES:
        message = get.add(Element(NS, "OofMessage"))
        message.add(Element(NS, flag_tag))
        enabled = _audience_enabled(settings, audience) and state != OofState.DISABLED
        message.add(Element(NS, "Enabled", text="1" if enabled else "0"))
        if settings is None:
            continue
        reply = settings.internal_reply if audience == "internal" else settings.external_reply
        if not reply:  # BodyType rides along only when a ReplyMessage is returned
            continue
        stored_type = (
            settings.internal_body_type if audience == "internal" else settings.external_body_type
        )
        message.add(
            Element(NS, "ReplyMessage", text=_convert_reply(reply, stored_type, requested_type))
        )
        message.add(Element(NS, "BodyType", text=requested_type))


def _parse_oof_messages(set_node: Element) -> list[tuple[str, bool, str | None, str]] | None:
    """Flatten Set > OofMessage* to (audience, enabled, reply, body_type) rows.

    One OofMessage may carry several AppliesTo* flags (the suite's cleanup
    resets all three audiences with a single message); each flag becomes a row.
    Returns None when a BodyType is invalid (property Status 5).
    """
    rows: list[tuple[str, bool, str | None, str]] = []
    for message in set_node.children:
        if message.tag != "OofMessage":
            continue
        body_type = _child_text(message, "BodyType")
        if body_type is not None and body_type.upper() not in _BODY_TYPES:
            return None
        enabled = _child_text(message, "Enabled") == "1"
        reply_el = message.find("ReplyMessage")
        reply = None if reply_el is None else (reply_el.text or "")
        normalized_type = (body_type or "TEXT").upper()
        for flag_tag, audience in _AUDIENCES:
            if message.find(flag_tag) is not None:
                rows.append((audience, enabled, reply, normalized_type))
    return rows


def _oof_set(ctx: EasContext, set_node: Element, result: Element) -> None:
    start_text = _child_text(set_node, "StartTime")
    end_text = _child_text(set_node, "EndTime")
    if (start_text is None) != (end_text is None):
        # One time bound without the other -> Oof Status 2 ([MS-ASCMD] R2272).
        result.add(Element(NS, "Status", text="2"))
        return
    rows = _parse_oof_messages(set_node)
    if rows is None:
        result.add(Element(NS, "Status", text="5"))
        return
    external = {
        audience: reply for audience, _enabled, reply, _bt in rows if audience != "internal"
    }
    if len(external) == 2 and external["known"] != external["unknown"]:
        # Exchange keeps one reply for both external audiences ([MS-ASCMD]
        # R5194); differing ones are conflicting arguments -> Status 6.
        result.add(Element(NS, "Status", text="6"))
        return

    stored = ctx.session.get(OofSettings, ctx.user.id)  # None: the column defaults apply
    state_text = _child_text(set_node, "OofState")
    state = _WIRE_TO_STATE.get(state_text, OofState.DISABLED) if state_text is not None else UNSET
    state_after = (
        state if state is not UNSET else (stored.state if stored is not None else OofState.DISABLED)
    )
    # The schedule exists only for OofState 2 ([MS-ASCMD] 2.2.3.124: "If the OofState element
    # value is not set to 2 and the StartTime and EndTime elements are submitted in the request,
    # the client does receive a successful response message, but the server does not store"
    # them). Keeping them would leave a stale window behind a Disabled/Enabled state, to come
    # back as the schedule of the next time-based one.
    start_utc = end_utc = UNSET
    if start_text is not None and end_text is not None and state_after == OofState.SCHEDULED:
        start_utc = parse_xs_datetime(start_text)
        end_utc = parse_xs_datetime(end_text)

    known = _audience_enabled(stored, "known")
    unknown = _audience_enabled(stored, "unknown")
    internal: dict[str, Any] = {}
    external_reply: Any = UNSET
    external_body_type: Any = UNSET
    for audience, enabled, reply, body_type in rows:
        if audience == "internal":
            internal = {
                "internal_enabled": enabled,
                "internal_reply": reply or "",
                "internal_body_type": body_type,
            }
            continue
        external_reply = reply or ""
        external_body_type = body_type
        if audience == "known":
            known = enabled
        else:
            unknown = enabled
    external_audience: Any = UNSET
    if "known" in external or "unknown" in external:
        # Unknown-external implies known-external in Exchange's model.
        external_audience = "all" if unknown else ("known" if known else "none")
    save_oof_settings(
        ctx.session,
        ctx.user.id,
        state=state,
        start_utc=start_utc,
        end_utc=end_utc,
        external_reply=external_reply,
        external_body_type=external_body_type,
        external_audience=external_audience,
        **internal,
    )
    result.add(Element(NS, "Status", text="1"))


def _oof(ctx: EasContext, request_prop: Element, response: Element) -> None:
    result = response.add(Element(NS, "Oof"))
    set_node = request_prop.find("Set")
    if set_node is not None:
        _oof_set(ctx, set_node, result)
    else:
        _oof_get(ctx, request_prop, result)


def _rights_management_information(
    _ctx: EasContext, _request_prop: Element, response: Element
) -> None:
    # No IRM: an empty template list. The Get > rm:RightsManagementTemplates
    # chain is mandatory in a success response (SettingsResponse.xsd requires
    # Get; a Status-only ack is schema-invalid, MSASCMD_S16_TC14).
    result = response.add(Element(NS, "RightsManagementInformation"))
    result.add(Element(NS, "Status", text="1"))
    get = result.add(Element(NS, "Get"))
    get.add(Element(RM_NS, "RightsManagementTemplates"))


_HANDLERS = {
    "DeviceInformation": _device_information,
    "DevicePassword": _device_password,
    "UserInformation": _user_information,
    "Oof": _oof,
    "RightsManagementInformation": _rights_management_information,
}


def _is_protocol_error(prop: Element) -> bool:
    """Malformed XML per [MS-ASCMD] R483: fail globally, return no properties."""
    if prop.tag != "DevicePassword":
        return False
    set_node = prop.find("Set")
    return set_node is None or not _child_text(set_node, "Password")


@command("Settings")
def handle_settings(ctx: EasContext) -> Element:
    response = Element(NS, "Settings")
    if ctx.request is not None and any(_is_protocol_error(p) for p in ctx.request.children):
        response.add(Element(NS, "Status", text="2"))
        return response
    response.add(Element(NS, "Status", text="1"))
    if ctx.request is not None:
        for prop in ctx.request.children:
            handler = _HANDLERS.get(prop.tag)
            if handler is not None:
                handler(ctx, prop, response)
            else:
                ack = response.add(Element(NS, prop.tag))
                ack.add(Element(NS, "Status", text="1"))
    return response
