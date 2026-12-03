"""SetUserOofSettings ([MS-OXWOOF] §3.1.4.2) — write Out-of-Office settings.

The inverse of :mod:`.getuseroofsettings` over the same shared
:class:`~pyexchangeserver.store.OofSettings` row (created on first write, as
the EAS Settings/Oof set path does). Only the fields present in the request are
applied, so a client that sends just t:OofState leaves the stored replies and
schedule untouched. An unrecognized OofState falls back to Disabled (mirroring
the EAS handler's tolerance) and an unrecognized ExternalAudience is ignored.
The mailbox-address rule matches the read side: only the authenticated user's
own address (or none) is accepted, anyone else's fails with ErrorAccessDenied.

A Scheduled state is validated before anything is written ([MS-OXWOOF] §3.1.4.2:
ErrorInvalidScheduledOofDuration "if the specified duration end time is not greater than the
start time, or if the end time does not occur in the future, or if the Duration element is not
set when the OofState element is set to Scheduled") -- a schedule that could never reply used to
be accepted and silently never fired. For the other states a Duration is stored if it parses
(an unparsable bound clears the schedule) and is not consulted.

What EWS cannot say is what the shared row is given: [MS-OXWOOF] replies are HTML (a plain-text
reply sent as ``text/plain`` would show the markup of an HTML one), so a reply this Set carries is
stored as HTML; and EWS has no per-audience switch for internal senders, so a Set that succeeds
leaves them enabled -- EAS Settings/Oof can switch internal replies off, and an EWS re-enable that
kept that setting would reply to nobody inside the organisation.
"""

from __future__ import annotations

from datetime import UTC, datetime
from xml.etree.ElementTree import Element

from ...oof import UNSET, parse_xs_datetime, save_oof_settings
from ...store import OofState
from ..soap import first_child
from .base import EwsContext, operation
from .getuseroofsettings import is_own_address, oof_response_message, requested_address

#: Audience values the store models ([MS-OXWOOF] ExternalAudience, decapitalized).
_AUDIENCES = frozenset({"none", "known", "all"})


def _child_text(element: Element, local: str) -> str | None:
    """A direct child's stripped text, or None when the child is absent."""
    child = first_child(element, local)
    if child is None:
        return None
    return (child.text or "").strip()


_parse_xs_datetime = parse_xs_datetime  # the shared parser (kept under its old name)


def _reply_message(container: Element, local: str) -> str | None:
    """t:InternalReply/t:ExternalReply's t:Message text, or None when absent."""
    reply = first_child(container, local)
    if reply is None:
        return None
    message = first_child(reply, "Message")
    if message is None:
        return ""
    return message.text or ""


def _scheduled_duration_error(
    state: OofState, duration: Element | None, now: datetime
) -> str | None:
    """ErrorInvalidScheduledOofDuration for a Scheduled state whose Duration cannot work."""
    if state != OofState.SCHEDULED:
        return None
    if duration is None:
        return "ErrorInvalidScheduledOofDuration"
    start_text = _child_text(duration, "StartTime")
    end_text = _child_text(duration, "EndTime")
    start = _parse_xs_datetime(start_text) if start_text else None
    end = _parse_xs_datetime(end_text) if end_text else None
    if start is None or end is None or end <= start or end <= now:
        return "ErrorInvalidScheduledOofDuration"
    return None


def _requested_state(request_settings: Element) -> OofState | None:
    """The state the request names (an unrecognized one reads Disabled); None if it names none."""
    state_text = _child_text(request_settings, "OofState")
    if state_text is None:
        return None
    try:
        return OofState(state_text.lower())
    except ValueError:
        return OofState.DISABLED


@operation("SetUserOofSettingsRequest")
def handle_set_user_oof_settings(ctx: EwsContext) -> str:
    def respond(response_class: str, code: str) -> str:
        message = oof_response_message(response_class, code)
        return f"<m:SetUserOofSettingsResponse>{message}</m:SetUserOofSettingsResponse>"

    address = requested_address(ctx.request)
    if address is not None and not is_own_address(ctx.user, address):
        return respond("Error", "ErrorAccessDenied")
    request_settings = first_child(ctx.request, "UserOofSettings")
    if request_settings is None:  # some senders use the response element name
        request_settings = first_child(ctx.request, "OofSettings")
    if request_settings is None:
        return respond("Error", "ErrorInvalidUserOofSettings")

    state = _requested_state(request_settings)
    duration_error = _scheduled_duration_error(
        state if state is not None else OofState.DISABLED,
        first_child(request_settings, "Duration"),
        datetime.now(UTC),
    )
    if duration_error is not None:
        return respond("Error", duration_error)  # nothing is applied
    audience_text = _child_text(request_settings, "ExternalAudience")
    start_utc = end_utc = UNSET
    duration = first_child(request_settings, "Duration")
    if duration is not None:
        start_text = _child_text(duration, "StartTime")
        end_text = _child_text(duration, "EndTime")
        start_utc = parse_xs_datetime(start_text) if start_text else None
        end_utc = parse_xs_datetime(end_text) if end_text else None
    internal = _reply_message(request_settings, "InternalReply")
    external = _reply_message(request_settings, "ExternalReply")
    save_oof_settings(
        ctx.session,
        ctx.user.id,
        state=state if state is not None else UNSET,
        external_audience=(
            audience_text.lower()
            if audience_text is not None and audience_text.lower() in _AUDIENCES
            else UNSET
        ),
        start_utc=start_utc,
        end_utc=end_utc,
        internal_reply=internal if internal is not None else UNSET,
        internal_body_type="HTML" if internal is not None else UNSET,
        external_reply=external if external is not None else UNSET,
        external_body_type="HTML" if external is not None else UNSET,
        # EWS has no switch for the internal audience: a Set that succeeds leaves it on.
        internal_enabled=True,
    )
    return respond("Success", "NoError")
