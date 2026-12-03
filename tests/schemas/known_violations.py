"""Schema violations the suite knowingly tolerates, each with its reason and its fix.

``tests/support/schema_validation.py`` validates every EAS/EWS response against Microsoft's XSDs. A
violation that cannot be fixed safely yet is recorded here so the gate stays green *and the debt
is explicit*. A change that fixes the behaviour removes its entry; never add an entry to hide a new
regression.

Matching: an entry covers a violation when ``proto`` is equal, ``context`` and ``path`` full-match
(regexes against the EAS command / EWS top-level element, and the prefix-free element path), and
``message`` (optional) is found by ``re.search`` in the validator message.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class KnownViolation:
    proto: str  # "EAS" or "EWS"
    context: str  # regex, EAS command / EWS top-level element name
    path: str  # regex, element path without prefixes or indexes
    reason: str  # why the server answers this way today
    fix: str  # what the server change is that removes it
    message: str = ""  # optional regex narrowing on the validator's message


KNOWN_VIOLATIONS: tuple[KnownViolation, ...] = (
    # ----- ActiveSync ---------------------------------------------------------------------------
    KnownViolation(
        proto="EAS",
        context="Sync",
        path=r"Sync/.*/ApplicationData/(StartDate|UtcStartDate|DueDate|UtcDueDate|DateCompleted)",
        message="xs:dateTime",
        reason=(
            "Task dates are stored and echoed verbatim. The tests post the compact calendar form "
            "(20260713T090000) where Tasks.xsd (and iOS) use extended xs:dateTime "
            "(2026-07-13T09:00:00.000Z). Fix = canonicalise task dates on store/serve, not a test "
            "change."
        ),
        fix="canonicalise task dates when they are stored and served",
    ),
    KnownViolation(
        proto="EAS",
        context="Sync",
        path=r"Sync/.*/ApplicationData/MeetingRequest/InstanceType",
        message="not expected",
        reason=(
            "Email.xsd makes MeetingRequest/DtStamp and GlobalObjId mandatory. They come from "
            "date_received and the stashed calendar UID, which a delivered invite always has; "
            "test_eas_drafts.py::test_meeting_draft_change_never_recomposed builds a bare "
            "IPM.Schedule.Meeting.Request item with neither. Not worth fabricating values here; "
            "making the MeetingRequest serializer total removes it."
        ),
        fix="make the MeetingRequest serializer total",
    ),
    # ----- EWS ----------------------------------------------------------------------------------
    # (none: the GetStreamingEvents m:Notification entry was fixed, see notification.py)
)
