"""Turn a real capture record into one that carries no personal data (see ``make_real_corpus.py``).

Default-deny. A text value survives only when its element is on an explicit *structural* list (a
status code, an enum, a date, a count, a sync key that is renumbered anyway); every other text is
replaced by a placeholder of its kind (``Person 3``, ``Subject 7``, ``user2@example.test``,
``Body 4``). One original maps to one placeholder for the whole corpus run, so the relations a
replay needs survive (the subject in a Sync Add is the subject the fixture delivers; the organizer
of an invite is the organizer of its MeetingResponse).

What is normalised rather than blanked: the device id and the user in an EAS query, the
``X-MS-PolicyKey`` header (dropped to 0: the capture holds no Provision, so there is no issued key
to present), server-minted ids and sync states of EWS (renumbered), and the EAS opaque ids.

The captured mailbox is the one identity that is mapped rather than blanked: it, its domain and the
host names under that domain (``mail.<domain>``, ``autodiscover.<domain>``, URLs, the EAS ``User=``
query, headers, XML and WBXML text, MIME) become ``OWN_MAILBOX``, ``OWN_DOMAIN`` and the same host
labels under ``OWN_DOMAIN``, whatever their case (:meth:`Sanitiser.scrub`). The replay harness
provisions whatever mailbox a transcript names, so the placeholder replays like the original did.

Everything the sanitiser replaces is remembered in :attr:`Sanitiser.originals`; that set is the
raw material of the leak gate.
"""

from __future__ import annotations

import base64
import re
from email.utils import formataddr, getaddresses
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode

from lxml import etree  # ty: ignore[unresolved-import]  (no stubs; compiled module)

from pyexchangeserver.eas.query import EasQueryError, build_base64_query, parse_query
from pyexchangeserver.eas.wbxml import Element, decode, encode
from pyexchangeserver.trafficcapture import eas_to_xml

#: What the captured mailbox, its domain and the hosts under that domain become in every transcript.
OWN_MAILBOX = "user-a@example.org"
OWN_LOCAL = "user-a"
OWN_DOMAIN = "example.org"
#: The domain of every OTHER person (their addresses are renumbered: ``user3@example.test``).
PLACEHOLDER_DOMAIN = "example.test"

# --------------------------------------------------------------------------- #
# EAS: which (namespace, tag) text may stay
# --------------------------------------------------------------------------- #

_ALL = "*"
EAS_KEEP: dict[str, Any] = {
    "AirSync": _ALL,
    "FolderHierarchy": {"Count", "ParentId", "ServerId", "Status", "SyncKey", "Type"},
    "Ping": _ALL,
    "MeetingResponse": _ALL,
    "Provision": _ALL,
    "GetItemEstimate": _ALL,
    "Move": _ALL,
    "AirSyncBase": {
        "EstimatedDataSize",
        "InstanceId",
        "IsInline",
        "Method",
        "NativeBodyType",
        "Truncated",
        "TruncationSize",
        "Type",
        "Preview",
    }
    - {"Preview"},
    "Calendar": {
        "AllDayEvent",
        "AppointmentReplyTime",
        "AttendeeStatus",
        "AttendeeType",
        "BusyStatus",
        "DayOfWeek",
        "DayOfMonth",
        "Deleted",
        "DisallowNewTimeProposal",
        "DtStamp",
        "EndTime",
        "ExceptionStartTime",
        "FirstDayOfWeek",
        "Interval",
        "IsLeapMonth",
        "MeetingStatus",
        "MonthOfYear",
        "Occurrences",
        "Reminder",
        "ResponseRequested",
        "ResponseType",
        "Sensitivity",
        "StartTime",
        "Timezone",
        "Type",
        "Until",
        "WeekOfMonth",
        "CalendarType",
    },
    "Email": {
        "AllDayEvent",
        "BusyStatus",
        "ContentClass",
        "DateReceived",
        "DayOfWeek",
        "DisallowNewTimeProposal",
        "DtStamp",
        "EndTime",
        "FlagType",
        "Importance",
        "InstanceType",
        "InternetCPID",
        "Interval",
        "MessageClass",
        "Occurrences",
        "Read",
        "ResponseRequested",
        "Sensitivity",
        "StartTime",
        "Status",
        "TimeZone",
        "Type",
        "Until",
        "MonthOfYear",
        "DayOfMonth",
        "WeekOfMonth",
    },
    "Email2": {"FirstDayOfWeek", "IsDraft", "MeetingMessageType", "LastVerbExecuted"},
    "Tasks": {
        "Complete",
        "DateCompleted",
        "DueDate",
        "Importance",
        "ReminderSet",
        "ReminderTime",
        "Sensitivity",
        "StartDate",
        "UtcDueDate",
        "UtcStartDate",
        "Type",
    },
    "Notes": {"LastModifiedDate", "MessageClass"},
    "Settings": {"Status", "BodyType", "Enabled", "OofState"},
    "Search": {"Status", "Range", "Total", "Name", "Options"},
}

#: Tags whose value is an address, a ``Name <addr>`` list, a name, a subject, a body or a place.
_ADDRESS_TAGS = {
    "Email",
    "OrganizerEmail",
    "Email1Address",
    "Email2Address",
    "Email3Address",
    "EmailAddress",
    "PrimarySmtpAddress",
    "SMTPAddress",
}
_ADDRESS_LIST_TAGS = {"From", "To", "Cc", "ReplyTo", "DisplayTo", "Organizer", "Sender"}
_NAME_TAGS = {
    "Name",
    "OrganizerName",
    "FirstName",
    "LastName",
    "MiddleName",
    "FileAs",
    "CompanyName",
    "FriendlyName",
    "Alias",
}
_SUBJECT_TAGS = {"Subject", "ThreadTopic", "ConversationTopic"}
_LOCATION_TAGS = {"Location", "DisplayName"}
_BODY_TAGS = {"Data"}

STANDARD_FOLDERS = {
    "Inbox",
    "Calendar",
    "Contacts",
    "Tasks",
    "Notes",
    "Drafts",
    "Sent Items",
    "Deleted Items",
    "Junk Email",
    "Outbox",
    "Journal",
    "Sync Issues",
    "Conflicts",
    "Local Failures",
    "Server Failures",
    "Recoverable Items",
    "Archive",
    "RSS Feeds",
    "Conversation History",
    "Top of Information Store",
    "Root",
    "msgfolderroot",
    "Deletions",
    "Versions",
    "Purges",
    "Recipient Cache",
    "Suggested Contacts",
    "Birthdays",
    "Yammer Root",
    "Finder",
    "Common Views",
    "Schedule",
    "Shortcuts",
    "Views",
    "Reminders",
    "To-Do Search",
    "Tracked Mail Processing",
    "Quick Step Settings",
    "Working Set",
    "Freebusy Data",
    "Conversation Action Settings",
    "ExternalContacts",
    "PersonMetadata",
    "TemporarySaves",
    "Audits",
    "Calendar Logging",
    "Clutter",
    "Social Activity Notifications",
    "ParkedMessages",
    "IPM_SUBTREE",
    "Spooler Queue",
}

# --------------------------------------------------------------------------- #
# EWS: element names whose text may stay (or that are replaced by id counters)
# --------------------------------------------------------------------------- #

EWS_KEEP = {
    "AppointmentSequenceNumber",
    "AppointmentState",
    "BaseShape",
    "BodyType",
    "CalendarItemType",
    "ChildFolderCount",
    "DateTimeCreated",
    "DateTimeReceived",
    "DateTimeSent",
    "DayOfWeek",
    "DaysOfWeek",
    "End",
    "EventType",
    "FolderClass",
    "HasAttachments",
    "IncludeMimeContent",
    "IncludesLastFolderInRange",
    "IncludesLastItemInRange",
    "Importance",
    "Interval",
    "IsAllDayEvent",
    "IsCancelled",
    "IsDraft",
    "IsRead",
    "IsRecurring",
    "ItemClass",
    "LastModifiedTime",
    "LegacyFreeBusyStatus",
    "MaxChangesReturned",
    "MeetingRequestWasSent",
    "Month",
    "NumberOfOccurrences",
    "Occurrence",
    "OriginalStart",
    "ReminderIsSet",
    "ReminderMinutesBeforeStart",
    "ResponseCode",
    "ResponseType",
    "Sensitivity",
    "Size",
    "Start",
    "StartDate",
    "TimeOffset",
    "To",
    "TotalCount",
    "UnreadCount",
    "FieldURI",
    "Traversal",
    "MyResponseType",
    "IsMeeting",
    "IsResponseRequested",
    "MeetingMessageType",
    "AttendeeType",
    "ResponseObjects",
    "Status",
    "Duration",
    "Type",
    "DistinguishedFolderId",
    "Offset",
    "RelativeYearlyRecurrence",
    "WeekendRule",
    "Day",
    "Hour",
}
EWS_ID_NAMES = {"SyncState", "SubscriptionId", "Watermark"}
EWS_ID_ATTRS = {"Id", "ChangeKey", "RootItemId", "RootItemChangeKey", "RecurringMasterId"}
_NUMERIC = re.compile(r"^-?\d+(\.\d+)?$")
_BOOL = re.compile(r"^(true|false)$", re.I)
_DATETIME = re.compile(r"^\d{4}-\d{2}-\d{2}(T[\d:.]+(Z|[+-]\d\d:\d\d)?)?$|^\d{8}T\d{6}Z$")
_DURATION = re.compile(r"^-?P[\dTHMSDWY.]+$")
_ADDRESS_RE = re.compile(r"[\w.+'-]+@[\w-]+(?:\.[\w-]+)+")
_EWS_NAME_TAGS = {
    "Name",
    "GivenName",
    "Surname",
    "FileAs",
    "CompleteName",
    "CompanyName",
    "DisplayName",
    "Initials",
    "MiddleName",
    "Nickname",
    "FullName",
}
_EWS_ADDRESS_TAGS = {"EmailAddress", "Address", "Email1", "Email2", "Email3", "ReplyTo"}
_EWS_SUBJECT_TAGS = {"Subject", "NormalizedSubject", "ConversationTopic", "InternetMessageId"}
_EWS_BODY_TAGS = {"Body", "MimeContent", "TextBody", "UniqueBody", "Preview"}
_EWS_LOCATION_TAGS = {"Location"}

#: What an HTTP/EAS record's headers may keep.
HEADER_KEEP = {
    "user-agent",
    "content-type",
    "accept-encoding",
    "ms-asprotocolversion",
    "x-ms-policykey",
}


class Sanitiser:
    """One run's mapping of originals to placeholders; ``originals`` collects what was replaced."""

    def __init__(self, captured: str = "") -> None:
        """``captured``: the mailbox the raw capture was recorded for (``""``: none to map)."""
        self.mailbox = OWN_MAILBOX
        self.captured = captured.strip().lower()
        self._identity = self._identity_pattern(self.captured)
        self.originals: set[str] = set()
        self._maps: dict[str, dict[str, str]] = {}
        self.devices: dict[str, str] = {}
        self.structural: set[str] = set()
        self.flags_dropped = 0

    @staticmethod
    def _identity_pattern(captured: str) -> re.Pattern[str] | None:
        if "@" not in captured:
            return None
        local, _, domain = captured.rpartition("@")
        mailbox = re.escape(local) + r"(?:@|%40)" + re.escape(domain)
        bare_local = r"(?<![A-Za-z0-9])" + re.escape(local) + r"(?![A-Za-z0-9])"
        return re.compile(f"{mailbox}|{re.escape(domain)}|{bare_local}", re.IGNORECASE)

    def scrub(self, text: str) -> str:
        """``text`` with the captured mailbox, its domain (so every host under it) and its local
        part replaced by the placeholders, case-insensitively."""
        pattern = self._identity
        if pattern is None or not text:
            return text
        local, _, domain = self.captured.rpartition("@")

        def swap(match: re.Match[str]) -> str:
            found = match.group(0).lower()
            if found == local:
                return OWN_LOCAL
            if found == domain:
                return OWN_DOMAIN
            return OWN_MAILBOX.replace("@", "%40" if "%40" in found else "@")

        return pattern.sub(swap, text)

    def _scrub_all(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.scrub(value)
        if isinstance(value, list):
            return [self._scrub_all(item) for item in value]
        if isinstance(value, dict):
            return {
                key: item if key == "wbxml_b64" else self._scrub_all(item)
                for key, item in value.items()
            }
        return value

    # -- placeholders ---------------------------------------------------------------------------

    def _placeholder(self, kind: str, original: str, template: str) -> str:
        mapping = self._maps.setdefault(kind, {})
        key = original.strip()
        if key not in mapping:
            mapping[key] = template.format(n=len(mapping) + 1)
        self.originals.add(original)
        return mapping[key]

    def address(self, original: str) -> str:
        if self.scrub(original.strip()).lower() == self.mailbox:
            return self.mailbox
        return self._placeholder("addr", original.strip().lower(), "user{n}@" + PLACEHOLDER_DOMAIN)

    def name(self, original: str) -> str:
        return self._placeholder("name", original, "Person {n}")

    def subject(self, original: str) -> str:
        return self._placeholder("subject", original, "Subject {n}")

    def location(self, original: str) -> str:
        return self._placeholder("location", original, "Location {n}")

    def text(self, original: str, kind: str = "text") -> str:
        return self._placeholder(kind, original, "Text {n}")

    def body(self, original: str) -> str:
        label = self._placeholder("body", original, "Body {n}")
        stripped = original.lstrip()
        if stripped[:1] == "<":
            return f"<html><body>{label}</body></html>"
        return label

    def folder(self, original: str) -> str:
        if original in STANDARD_FOLDERS:
            self.structural.add(original)
            return original
        return self._placeholder("folder", original, "Folder {n}")

    def device(self, original: str) -> str:
        if original not in self.devices:
            self.devices[original] = f"PYXDEVICE{len(self.devices) + 1:04d}"
        self.originals.add(original)
        return self.devices[original]

    def identifier(self, original: str, prefix: str = "ID") -> str:
        """Server-minted ids (EWS ids, change keys, sync states, EAS opaque ids)."""
        number = len(self._maps.setdefault("id", {})) + 1
        mapping = self._maps["id"]
        if original not in mapping:
            mapping[original] = f"{prefix}{number:05d}"
        self.originals.add(original)
        return mapping[original]

    def address_list(self, original: str) -> str:
        parts = []
        pairs = getaddresses([original]) or []
        if not pairs:
            return self.text(original)
        for name, addr in pairs:
            if not addr and name:
                parts.append(self.name(name))
                continue
            shown = self.name(name) if name and name.strip().lower() != addr.lower() else ""
            parts.append(formataddr((shown, self.address(addr))) if addr else shown)
        return ", ".join(part for part in parts if part)

    # -- EAS ------------------------------------------------------------------------------------

    def _scrubbed(self, value: str) -> str:
        """``scrub``, remembering the original when it held the captured identity (so the rest
        of it, e.g. a colleague's local part, still counts as replaced)."""
        clean = self.scrub(value)
        if clean != value:
            self.originals.add(value)
        return clean

    def eas_text(self, ns: str, tag: str, value: str) -> str:
        value = self._scrubbed(value)
        if tag == "SyncKey" and value != "0":
            return self.identifier(value, "SK")
        if tag == "DateReceived":  # whole seconds: a fixture can only deliver at a second
            value = re.sub(r"\.\d+Z$", ".000Z", value)
        keep = EAS_KEEP.get(ns)
        if keep == _ALL or (keep is not None and tag in keep):
            self.structural.add(value)
            return value
        if tag in _ADDRESS_TAGS:
            return self.address(value) if "@" in value else self.text(value)
        if tag in _ADDRESS_LIST_TAGS:
            return self.address_list(value)
        if tag in _NAME_TAGS or (ns in ("Search", "GAL") and tag == "DisplayName"):
            return self.name(value)
        if tag == "SyncKey" and value != "0":
            return self.identifier(value, "SK")
        if tag in _SUBJECT_TAGS:
            return self.subject(value)
        if ns == "FolderHierarchy" and tag == "DisplayName":
            return self.folder(value)
        if tag in _LOCATION_TAGS:
            return self.location(value)
        if tag in _BODY_TAGS:
            return self.body(value)
        if tag == "UID":
            return self._placeholder("uid", value, "uid-{n}@" + PLACEHOLDER_DOMAIN)
        if tag == "GlobalObjId":
            return base64.b64encode(self._placeholder("goid", value, "goid-{n}").encode()).decode()
        if tag == "Query":
            return self.text(value, "query")
        return self.text(value)

    def eas_tree(self, tree: Element) -> None:
        stack = [tree]
        while stack:
            element = stack.pop()
            # A follow-up flag is state the mailbox owner set by hand; the replay's fixtures cannot
            # set one, so the recorded Flag is dropped (counted in ``flags_dropped``).
            kept = [c for c in element.children if not (c.ns == "Email" and c.tag == "Flag")]
            self.flags_dropped += len(element.children) - len(kept)
            element.children = kept
            if element.text:
                element.text = self.eas_text(element.ns, element.tag, element.text)
            if element.data is not None:
                label = self.identifier(base64.b64encode(element.data).decode(), "OP")
                element.data = label.encode()
            stack.extend(element.children)

    def eas_body(self, body: dict[str, Any]) -> None:
        raw = body.get("wbxml_b64")
        if not raw:
            return
        tree = decode(base64.b64decode(raw))
        self.eas_tree(tree)
        wire = encode(tree)
        body["wbxml_b64"] = base64.b64encode(wire).decode("ascii")
        body["xml"] = eas_to_xml(tree)[0]
        body["size"] = len(wire)

    def eas_query(self, query: str) -> tuple[str, str]:
        """``(sanitised query, device id)``; the policy key is dropped (module docstring)."""
        if "cmd=" in query.lower():
            pairs = parse_qsl(query, keep_blank_values=True)
            out: list[tuple[str, str]] = []
            device = ""
            for name, value in pairs:
                low = name.lower()
                if low == "deviceid":
                    device = self.device(value)
                    value = device
                elif low == "user":
                    self.originals.add(value)
                    value = self.mailbox
                out.append((name, value))
            return urlencode(out, safe="@"), device
        parsed = parse_query(query)
        device = self.device(parsed.device_id)
        parsed.device_id = device
        parsed.policy_key = None
        if "User" in parsed.params:
            self.originals.add(parsed.params["User"])
            parsed.params["User"] = self.mailbox
        return quote(build_base64_query(parsed), safe=""), device

    # -- EWS ------------------------------------------------------------------------------------

    def _ews_value(self, local: str, value: str) -> str:
        value = self._scrubbed(value)
        stripped = value.strip()
        if local in EWS_ID_NAMES:
            return self.identifier(stripped, local[:2].upper()) if stripped else value
        if local in _EWS_ADDRESS_TAGS:
            return self.address(stripped) if "@" in stripped else self.text(stripped)
        if local in _EWS_NAME_TAGS:
            return self.folder(stripped) if local == "DisplayName" else self.name(stripped)
        if local in _EWS_SUBJECT_TAGS:
            return self.subject(stripped)
        if local in _EWS_BODY_TAGS:
            return self.body(stripped)
        if local in _EWS_LOCATION_TAGS:
            return self.location(stripped)
        if (
            local in EWS_KEEP
            or _NUMERIC.match(stripped)
            or _BOOL.match(stripped)
            or _DATETIME.match(stripped)
            or _DURATION.match(stripped)
        ):
            self.structural.add(stripped)
            return value
        return self.text(stripped)

    def ews_xml(self, text: str) -> str:
        parser = etree.XMLParser(resolve_entities=False, no_network=True)
        root = etree.fromstring(text.encode("utf-8"), parser)
        for node in root.iter():
            if not isinstance(node.tag, str):
                continue
            local = etree.QName(node).localname
            if node.text and node.text.strip() and not len(node):
                node.text = self._ews_value(local, node.text)
            for attr, value in list(node.attrib.items()):
                if attr in EWS_ID_ATTRS and value:
                    node.set(attr, self.identifier(value))
                else:
                    node.set(attr, self._scrubbed(value))
                    self.structural.add(node.get(attr) or "")
        out = etree.tostring(root, encoding="unicode")
        return text.split("?>", 1)[0] + "?>" + out if text.startswith("<?xml") else out

    # -- a whole record -------------------------------------------------------------------------

    def record(self, record: dict[str, Any]) -> dict[str, Any]:
        """A sanitised copy of one capture record (fresh dicts; the input is not modified)."""
        import copy

        out = copy.deepcopy(record)
        proto = out.get("proto")
        device = ""
        if proto == "EAS":
            try:
                out["query"], device = self.eas_query(out["query"])
            except EasQueryError:
                out["query"] = ""
            eas = out.get("eas") or {}
            if eas:
                eas["device_id"] = device
            for key in ("request", "response"):
                self.eas_body(out.get(key) or {})
        elif proto in ("EWS", "AUTOD"):
            for key in ("request", "response"):
                body = out.get(key) or {}
                if body.get("text"):
                    body["text"] = self.ews_xml(body["text"])
                    body["size"] = len(body["text"].encode("utf-8"))
        headers = out.get("request_headers") or {}
        kept: dict[str, str] = {}
        for name, value in headers.items():
            low = name.lower()
            if low not in HEADER_KEEP:
                continue
            kept[name] = "0" if low == "x-ms-policykey" else value
        out["request_headers"] = kept
        out["response_headers"] = {}
        out["ts"] = ""
        out["duration_ms"] = 0
        out = self._scrub_all(out)
        out["mailbox"] = self.mailbox
        return out
