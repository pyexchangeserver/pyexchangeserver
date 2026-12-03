"""EAS data-class serializers, registered by folder container class."""

from __future__ import annotations

from .base import REGISTRY, DataClass, class_fence, for_folder, is_served, register
from .calendar import CALENDAR, CalendarClass
from .contacts import CONTACTS
from .email import (
    BodyPartPreference,
    BodyPreference,
    EmailClass,
    UnsupportedChangeError,
    serialize_email,
    serialize_email_properties,
)
from .notes import NOTES
from .tasks import TASKS

register("IPF.Note", EmailClass())
register("IPF.StickyNote", NOTES)
register("IPF.Contact", CONTACTS)
register("IPF.Task", TASKS)
register("IPF.Appointment", CALENDAR)

__all__ = [
    "CALENDAR",
    "CONTACTS",
    "NOTES",
    "REGISTRY",
    "TASKS",
    "BodyPartPreference",
    "BodyPreference",
    "CalendarClass",
    "DataClass",
    "EmailClass",
    "UnsupportedChangeError",
    "class_fence",
    "for_folder",
    "is_served",
    "register",
    "serialize_email",
    "serialize_email_properties",
]
