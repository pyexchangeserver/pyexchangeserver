r"""Cut sanitised REAL-recording transcripts out of device captures
(``tests/device/real/corpus_real/``).

    PYTHONPATH=tests/support:tests/device uv run python -m replay.make_real_corpus CAPTURES [--out
    D] [--mailbox ADDRESS] [--hashes PATH] [--verify|--check]

``CAPTURES`` is the directory holding the raw ``<mailbox>.YYYY-MM-DD.jsonl`` capture-mode files
(extract the raw capture archive into a scratch directory, never into the repo, and delete it
afterwards). A directory whose records name more than one mailbox is refused unless
``--mailbox`` chooses one. The captured mailbox, its domain and the host names under it become
``user-a@example.org``, ``example.org`` and ``<host>.example.org`` (:mod:`replay.sanitise`).
The raw files never enter the repository; what
is written here is

* one transcript per sequence in :data:`SEQUENCES` -- the recorded request/response lines of that
  sequence, in the capture-mode format the replay harness reads, **sanitised** by
  :mod:`replay.sanitise` (addresses, names, subjects, bodies, places replaced by placeholders;
  device id, policy key, sync keys and ids normalised);
* ``fixture`` lines derived from what the recorded responses *added* (a mail, an invite, a
  contact...), so a fresh server holds the mailbox the device saw, with placeholder content;
* ``replay`` expectations derived from the recorded responses (Add counts, MeetingResponse
  Status, the folder set), on top of the always-on status/schema checks;
* with ``--hashes PATH``, a file of the salted hashes of every identifying token of the capture,
  which stays OUTSIDE the repository; ``test_real_corpus_leak.py`` uses it
  (``PYX_FORBIDDEN_HASHES``) to prove the committed files hold none of them.

The **leak gate** runs before anything is written: the forbidden tokens come from the raw capture
(everything the sanitiser replaced, tokenised by :mod:`replay.leakcheck`, minus protocol-structural
words, plus the captured mailbox, its domain and its hosts, which are always forbidden), and a
transcript in which any of them survives is refused -- nothing is written.

Sequences are cut by the capture's own timestamps (``DATE`` file, ``T0..T1`` window, a client
filter): when a future capture has a better recording, add a row to :data:`SEQUENCES`.
Recorded GetStreamingEvents and Ping lines are dropped: they are long polls whose answer is timing,
not content (the harness would skip or clamp them).
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import re
import secrets
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import format_datetime
from pathlib import Path
from typing import Any

from pyexchangeserver.eas.wbxml import Element, decode, encode
from pyexchangeserver.trafficcapture import eas_to_xml
from replay import leakcheck
from replay.sanitise import Sanitiser

REAL_DIR = Path(__file__).parents[1] / "real" / "corpus_real"
CAPTURE_GLOB = "*.jsonl"

#: Words that placeholders and the harness itself produce; never forbidden.
PLACEHOLDER_WORDS = frozenset(
    [
        "person",
        "subject",
        "body",
        "text",
        "location",
        "folder",
        "query",
        "user",
        "example",
        "test",
        "uid",
        "goid",
        "pyx",
        "html",
    ]
)


# --------------------------------------------------------------------------- #
# Which records make a sequence
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Sequence:
    name: str
    date: str  # capture file date, YYYY-MM-DD
    t0: str  # window start, HH:MM:SS (UTC, the capture's own ``ts``)
    t1: str  # window end (inclusive)
    client: str
    description: str
    mirrors: str
    pick: Callable[[dict[str, Any]], bool]
    notes: str = ""
    #: Records of earlier in the day to prepend (e.g. the SyncFolderHierarchy that taught the
    #: client its folder ids): ``(HH:MM:SS, HH:MM:SS, predicate)``.
    prelude: tuple[str, str, Callable[[dict[str, Any]], bool]] | None = None
    rebase: bool = False


def _ua(record: dict[str, Any]) -> str:
    return str(record.get("user_agent") or "")


def _ops(record: dict[str, Any]) -> list[str]:
    return list((record.get("ews") or {}).get("ops") or [])


def _is_long_poll(record: dict[str, Any]) -> bool:
    """Requests whose answer is timing: a Ping, an EWS stream, a held Sync that ended empty."""
    cmd = (record.get("eas") or {}).get("cmd")
    held = cmd == "Sync" and not (record.get("response") or {}).get("size")
    return "GetStreamingEvents" in _ops(record) or cmd == "Ping" or held


def _full_hierarchy(record: dict[str, Any]) -> bool:
    """A SyncFolderHierarchy whose answer lists the folders (not an empty incremental one)."""
    reply = (record.get("response") or {}).get("text") or ""
    return "SyncFolderHierarchy" in _ops(record) and "<t:CalendarFolder" in reply


def _eas_iphone(record: dict[str, Any]) -> bool:
    return record.get("proto") == "EAS" and "iPhone" in _ua(record)


def _ews_any(record: dict[str, Any]) -> bool:
    return record.get("proto") == "EWS" and "pyx-harness" not in _ua(record)


def _ews_mail(record: dict[str, Any]) -> bool:
    return _ews_any(record) and "Mail/" in _ua(record)


def _ews_calendar_app(record: dict[str, Any]) -> bool:
    return _ews_any(record) and "ExchangeSync" in _ua(record)


def _eas_search(record: dict[str, Any]) -> bool:
    return _eas_iphone(record) and (record.get("eas") or {}).get("cmd") == "Search"


SEQUENCES: tuple[Sequence, ...] = (
    Sequence(
        name="real_macos_ews_bringup",
        date="2026-10-13",
        t0="15:45:56",
        t1="15:46:10",
        client="macOS Internet Accounts / Calendar / Contacts (AppleExchangeWebServices/844)",
        description=(
            "A Mac adding the Exchange account to a new empty mailbox: GetFolder, Subscribe, "
            "SyncFolderHierarchy, the first SyncFolderItems of every folder, and the Contacts "
            "agent's own hierarchy walk."
        ),
        mirrors="macOS 27 Internet Accounts + Calendar + Contacts (EWS), first account setup",
        pick=lambda r: _ews_any(r) and not _is_long_poll(r),
        rebase=True,
    ),
    Sequence(
        name="real_macos_mail_bringup",
        date="2026-10-14",
        t0="00:21:14",
        t1="00:26:15",
        client="macOS Mail (AppleExchangeWebServices/844 Mail/3901.1)",
        description=(
            "Mail's start-up pass over an account that already has its folders: the hierarchy "
            "sync, the empty-folder SyncFolderItems per folder, and its GetItem."
        ),
        mirrors="macOS 27 Mail (EWS), launch / reconnect",
        pick=lambda r: _ews_mail(r) and not _is_long_poll(r),
        prelude=("00:00:00", "00:21:13", lambda r: _ews_mail(r) and _full_hierarchy(r)),
        rebase=True,
    ),
    Sequence(
        name="real_macos_calendar_edit",
        date="2026-10-14",
        t0="00:23:00",
        t1="00:26:06",
        client="macOS Calendar (AppleExchangeWebServices/844 ExchangeSync)",
        description=(
            "A Mac user creating two events and editing them: CreateItem (CalendarItem), "
            "SyncFolderItems, GetItem, UpdateItem."
        ),
        mirrors="macOS 27 Calendar (EWS), create and edit events",
        pick=lambda r: (
            _ews_any(r)
            and not _is_long_poll(r)
            and set(_ops(r)) & {"CreateItem", "UpdateItem", "SyncFolderItems", "GetItem"} != set()
            and "Mail/" not in _ua(r)
        ),
        prelude=("00:00:00", "00:23:00", lambda r: _ews_any(r) and _full_hierarchy(r)),
        rebase=True,
    ),
    Sequence(
        name="real_iphone_eas_session",
        date="2026-10-15",
        t0="22:36:24",
        t1="22:41:20",
        client="iPhone 17 (Apple-iPhone17C2/2401.446), iOS 26",
        description=(
            "An iPhone's account start-up (Settings, FolderSync, the first Sync of every folder) "
            "followed by mail and meeting invitations arriving and the two MeetingResponse "
            "accepts, each followed by its Sync."
        ),
        mirrors="iOS 26 Mail + Calendar (EAS 16.1): bring-up, push sync, meeting accept",
        pick=lambda r: _eas_iphone(r) and not _is_long_poll(r),
        notes=(
            "The capture holds no Provision (the phone was provisioned before capture started): "
            "the policy key is dropped to 0 in every request, which this server accepts."
        ),
    ),
    Sequence(
        name="real_iphone_gal_search",
        date="2026-10-16",
        t0="00:28:00",
        t1="00:28:40",
        client="iPhone 17 (Apple-iPhone17C2/2401.446), iOS 26",
        description="Three GAL searches (Store GAL, Range 0-100) typed into Mail's address field.",
        mirrors="iOS 26 Mail recipient completion (EAS Search, GAL)",
        pick=_eas_search,
    ),
)


def load_capture(directory: Path, mailbox: str | None = None) -> dict[str, list[dict[str, Any]]]:
    """``date -> records`` (file order) of every capture file under ``directory``.

    The records name their mailbox. More than one mailbox in the directory is refused unless
    ``mailbox`` chooses one (then only its records are kept)."""
    out: dict[str, list[dict[str, Any]]] = {}
    for path in sorted(directory.glob(CAPTURE_GLOB)):
        match = re.search(r"(\d{4}-\d{2}-\d{2})\.jsonl$", path.name)
        if match:
            out.setdefault(match.group(1), []).extend(
                json.loads(line) for line in path.read_text("utf-8").splitlines() if line.strip()
            )
    named = {
        str(record.get("mailbox") or "").strip().lower()
        for records in out.values()
        for record in records
    } - {""}
    if mailbox is not None:
        chosen = mailbox.strip().lower()
        if chosen not in named:
            raise SystemExit(
                f"--mailbox: none of the records is for that mailbox ({len(named)} found)"
            )
    elif len(named) > 1:
        raise SystemExit(
            f"the captures name {len(named)} mailboxes; choose one with --mailbox ADDRESS"
        )
    else:
        chosen = next(iter(named), "")
    return {
        date: kept
        for date, records in out.items()
        if (kept := [r for r in records if str(r.get("mailbox") or "").strip().lower() == chosen])
    }


def captured_mailbox(captures: dict[str, list[dict[str, Any]]]) -> str:
    """The one mailbox the (already chosen) capture records are for."""
    named = {
        str(record.get("mailbox") or "").strip().lower()
        for records in captures.values()
        for record in records
    } - {""}
    if len(named) != 1:
        raise SystemExit(f"the captures name {len(named)} mailboxes; expected exactly one")
    return next(iter(named))


def captured_hosts(captures: dict[str, list[dict[str, Any]]], mailbox: str) -> set[str]:
    """Every host name under the captured mailbox's domain that the capture mentions."""
    domain = mailbox.rpartition("@")[2]
    pattern = re.compile(r"(?:[A-Za-z0-9-]+\.)*" + re.escape(domain), re.IGNORECASE)
    hosts: set[str] = set()
    for records in captures.values():
        for record in records:
            for text in leakcheck.strings_of_record(record):
                hosts.update(found.lower() for found in pattern.findall(text))
    return hosts


def identity_tokens(mailbox: str, hosts: set[str]) -> set[str]:
    """The tokens naming the captured identity: mailbox, local part, domain, hosts and the
    domain's own labels (not its top-level label, which is too short to mean anything)."""
    local, _, domain = mailbox.rpartition("@")
    labels = domain.split(".")[:-1]
    return {mailbox, local, domain, *hosts, *(label for label in labels if len(label) >= 3)}


def _clock(record: dict[str, Any]) -> str:
    return str(record.get("ts", ""))[11:19]


def select(sequence: Sequence, captures: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
    records = captures.get(sequence.date)
    if records is None:
        raise SystemExit(f"{sequence.name}: no capture file for {sequence.date}")
    chosen: list[dict[str, Any]] = []
    if sequence.prelude is not None:
        _, _, pick = sequence.prelude
        start = f"{sequence.date}T{sequence.t0}"
        earlier = [
            r
            for day in sorted(captures)
            if day <= sequence.date
            for r in captures[day]
            if str(r["ts"])[:19] < start and pick(r) and not _is_long_poll(r)
        ]
        earlier.sort(key=lambda r: str(r["ts"]))
        chosen += earlier[-1:]
    window = [r for r in records if sequence.t0 <= _clock(r) <= sequence.t1 and sequence.pick(r)]
    window.sort(key=lambda r: str(r["ts"]))
    chosen += window
    return chosen


# --------------------------------------------------------------------------- #
# Rebasing: a window that starts mid-session
# --------------------------------------------------------------------------- #

_SYNC_STATE = re.compile(r"(<(?:m:)?SyncState>)([^<]*)(</(?:m:)?SyncState>)")


_SYNC_FOLDER = re.compile(r"SyncFolderId>\s*<t:FolderId[^>]*Id=\"([^\"]+)\"")


def rebase_ews(records: list[dict[str, Any]]) -> int:
    """Blank every EWS SyncState the window did not itself receive *for that folder* (the same
    state string is issued to every folder of an unchanged mailbox, so the folder is part of the
    key); the request then is a fresh sync. Returns how many were blanked."""
    produced: set[tuple[str, str]] = set()
    blanked = 0
    for record in records:
        request = record.get("request") or {}
        text = request.get("text") or ""
        folder = next(iter(_SYNC_FOLDER.findall(text)), "")
        if text:

            def fix(match: re.Match[str], folder: str = folder) -> str:
                nonlocal blanked
                if match.group(2) and (folder, match.group(2)) not in produced:
                    blanked += 1
                    return f"{match.group(1)}{match.group(3)}"
                return match.group(0)

            request["text"] = _SYNC_STATE.sub(fix, text)
            request["size"] = len(request["text"].encode("utf-8"))
        reply = (record.get("response") or {}).get("text")
        if reply:
            produced.update((folder, m.group(2)) for m in _SYNC_STATE.finditer(reply))
    return blanked


_EWS_REF = re.compile(r"\b(?:ID|SU)\d{5}\b")


def drop_unknown_refs(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop every EWS record whose request names an id (folder, item, subscription) that no earlier
    record of the window returned: it depends on state from before the window, which a fresh
    server cannot reproduce. The ones after it that depend on its answers go too."""
    produced: set[str] = set()
    kept: list[dict[str, Any]] = []
    for record in records:
        if record.get("proto") != "EWS":
            kept.append(record)
            continue
        request = (record.get("request") or {}).get("text") or ""
        if set(_EWS_REF.findall(request)) <= produced:
            kept.append(record)
            produced.update(_EWS_REF.findall((record.get("response") or {}).get("text") or ""))
    return kept


# --------------------------------------------------------------------------- #
# Fixtures: what the recorded responses added
# --------------------------------------------------------------------------- #


def _tree(body: dict[str, Any] | None) -> Element | None:
    raw = (body or {}).get("wbxml_b64")
    return decode(base64.b64decode(raw)) if raw else None


def _find(element: Element, ns: str, tag: str) -> Element | None:
    stack = [element]
    while stack:
        node = stack.pop(0)
        if node.ns == ns and node.tag == tag:
            return node
        stack = node.children + stack
    return None


def _text(element: Element | None, ns: str, tag: str) -> str:
    node = _find(element, ns, tag) if element is not None else None
    return node.text or "" if node is not None else ""


def _rfc2822(received: str) -> str:
    try:
        moment = datetime.fromisoformat(received.replace("Z", "+00:00"))
    except ValueError:
        moment = datetime(2026, 7, 31, 10, 0, tzinfo=UTC)
    return format_datetime(moment.astimezone(UTC))


def _compact(value: str) -> str:
    return re.sub(r"[-:]", "", value).split(".")[0].rstrip("Z") + "Z" if value else ""


def fixtures_of_add(add: Element, invite_uids: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    """The fixture spec reproducing one recorded Sync ``Add`` (already sanitised); None to skip."""
    data = add.find("ApplicationData")
    if data is None:
        return None
    namespaces = {child.ns for child in data.children}
    if "Email" in namespaces:
        subject = _text(data, "Email", "Subject")
        sender = _text(data, "Email", "From")
        date = _rfc2822(_text(data, "Email", "DateReceived"))
        body = _text(data, "AirSyncBase", "Data") or subject
        meeting = _find(data, "Email", "MeetingRequest")
        if meeting is not None:
            return {
                "kind": "invite",
                "uid": _text(data, "Calendar", "UID")
                or _text(meeting, "Calendar", "UID")
                or f"invite-{subject}",
                "summary": subject,
                "organizer": _text(meeting, "Email", "Organizer") or sender,
                "start": _compact(_text(meeting, "Email", "StartTime")),
                "end": _compact(_text(meeting, "Email", "EndTime")),
                "location": _text(meeting, "Email", "Location"),
                "date": date,
            }
        klass = _text(data, "Email", "MessageClass")
        partstat = {
            "IPM.Schedule.Meeting.Resp.Pos": "ACCEPTED",
            "IPM.Schedule.Meeting.Resp.Neg": "DECLINED",
            "IPM.Schedule.Meeting.Resp.Tent": "TENTATIVE",
        }.get(klass)
        if partstat is not None or klass == "IPM.Schedule.Meeting.Canceled":
            return {
                "kind": "invite",
                "method": "CANCEL" if partstat is None else "REPLY",
                "partstat": partstat or "ACCEPTED",
                "uid": _text(data, "Calendar", "UID") or f"reply-{subject}",
                "summary": subject,
                "organizer": sender or "Person 0 <user0@example.test>",
                "start": "20260731T100000Z",
                "end": "20260731T110000Z",
                "date": date,
                "reply": True,
            }
        spec: dict[str, Any] = {
            "kind": "mail",
            "subject": subject,
            "from": sender or "Person 0 <user0@example.test>",
            "date": date,
            "body": re.sub(r"<[^>]+>", "", body),
            "read": _text(data, "Email", "Read") == "1",
        }
        if body.lstrip().startswith("<"):
            spec["html"] = body
        return spec
    if "Calendar" in namespaces:
        uid = _text(data, "Calendar", "UID")
        if uid in invite_uids:
            return {"kind": "placement", "uid": uid}  # delivering the invite makes this event
        return {
            "kind": "event",
            "subject": _text(data, "Calendar", "Subject"),
            "start": _compact(_text(data, "Calendar", "StartTime")),
            "end": _compact(_text(data, "Calendar", "EndTime")),
            "uid": _text(data, "Calendar", "UID"),
        }
    if "Contacts" in namespaces:
        return {
            "kind": "contact",
            "first": _text(data, "Contacts", "FirstName") or "Person",
            "last": _text(data, "Contacts", "LastName") or "Contact",
            "email": _text(data, "Contacts", "Email1Address"),
            "phone": _text(data, "Contacts", "MobilePhoneNumber"),
            "company": _text(data, "Contacts", "CompanyName"),
        }
    if "Tasks" in namespaces:
        return {"kind": "task", "subject": _text(data, "Tasks", "Subject")}
    if "Notes" in namespaces:
        return {
            "kind": "note",
            "subject": _text(data, "Notes", "Subject"),
            "body": _text(data, "AirSyncBase", "Data"),
        }
    return None


def galify(records: list[dict[str, Any]]) -> dict[str, str]:
    """GAL searches: the recorded hit becomes a directory entry (an extra account named like the
    placeholder person), and the query -- whatever was typed -- becomes that name so the live GAL
    finds it. Returns ``address -> display name`` of the entries to provision."""
    people: dict[str, str] = {}
    for record in records:
        if (record.get("eas") or {}).get("cmd") != "Search" or record.get("proto") != "EAS":
            continue
        tree = _tree(record.get("response"))
        request = _tree(record.get("request"))
        if tree is None or request is None:
            continue
        name = _text(tree, "GAL", "DisplayName")
        address = _text(tree, "GAL", "EmailAddress")
        query = _find(request, "Search", "Query")
        if name and address and query is not None:
            people[address.lower()] = name
            query.text = name
            wire = encode(request)
            record["request"]["wbxml_b64"] = base64.b64encode(wire).decode("ascii")
            record["request"]["xml"] = eas_to_xml(request)[0]
            record["request"]["size"] = len(wire)
    return people


_EWS_TYPES = "{http://schemas.microsoft.com/exchange/services/2006/types}"


_ROLE_OF_NAME = {
    "Inbox": "inbox",
    "Drafts": "drafts",
    "Sent Items": "sent",
    "Deleted Items": "deleted",
    "Junk Email": "junk",
    "Outbox": "outbox",
}


def learn_folder_names(response_text: str, names: dict[str, str]) -> None:
    """Remember ``FolderId -> DisplayName`` from a hierarchy / GetFolder response."""
    from lxml import etree  # ty: ignore[unresolved-import]

    try:
        root = etree.fromstring(response_text.encode("utf-8"))
    except etree.XMLSyntaxError:
        return
    for node in root.iter():
        if not isinstance(node.tag, str):
            continue
        ident = node.find(f"{_EWS_TYPES}FolderId")
        label = node.find(f"{_EWS_TYPES}DisplayName")
        if ident is not None and label is not None and ident.get("Id"):
            names[ident.get("Id", "")] = (label.text or "").strip()


def ews_fixtures(
    response_text: str, created: set[str], folder: str = ""
) -> list[tuple[str, dict[str, Any]]]:
    """``(item id, fixture spec)`` for every item a SyncFolderItems response creates (the ones the
    window itself did not create with a CreateItem are the mailbox the client found)."""
    from lxml import etree  # ty: ignore[unresolved-import]

    out: list[tuple[str, dict[str, Any]]] = []
    try:
        root = etree.fromstring(response_text.encode("utf-8"))
    except etree.XMLSyntaxError:
        return out
    for create in root.iter(f"{_EWS_TYPES}Create"):
        for item in create:
            if not isinstance(item.tag, str):
                continue
            kind = etree.QName(item).localname
            ident = item.find(f"{_EWS_TYPES}ItemId")
            item_id = ident.get("Id", "") if ident is not None else ""
            if not item_id or item_id in created:
                continue

            def field(name: str, item: Any = item) -> str:
                node = item.find(f"{_EWS_TYPES}{name}")
                return (node.text or "").strip() if node is not None else ""

            subject = field("Subject") or f"Subject {item_id}"
            kind = {
                "Notes": "StickyNote",
                "Contacts": "Contact",
                "Tasks": "Task",
                "Calendar": "CalendarItem",
            }.get(folder, kind)
            if kind == "StickyNote":
                out.append((item_id, {"kind": "note", "subject": subject, "body": subject}))
            elif kind == "Message":
                mail: dict[str, Any] = {
                    "kind": "mail",
                    "subject": subject,
                    "from": "Person 0 <user0@example.test>",
                    "date": _rfc2822(field("DateTimeReceived")),
                    "read": field("IsRead") == "true",
                }
                role = _ROLE_OF_NAME.get(folder, "inbox")
                if role != "inbox":
                    mail["folder"] = role
                out.append((item_id, mail))
            elif kind == "CalendarItem":
                out.append(
                    (
                        item_id,
                        {
                            "kind": "event",
                            "subject": subject,
                            "start": _compact(field("Start")) or "20260731T100000Z",
                            "end": _compact(field("End")) or "20260731T110000Z",
                            "uid": f"uid-{item_id}@example.test",
                        },
                    )
                )
            elif kind == "Contact":
                out.append((item_id, {"kind": "contact", "first": subject, "last": "Contact"}))
            elif kind == "Task":
                out.append((item_id, {"kind": "task", "subject": subject}))
    return out


_EAS_ROLE_OF_TYPE = {"2": "inbox", "3": "drafts", "4": "deleted", "5": "sent", "6": "outbox"}


def learn_eas_roles(tree: Element | None, roles: dict[str, str]) -> None:
    """``CollectionId -> role`` of the mail folders a FolderSync response lists."""
    if tree is None or tree.tag != "FolderSync":
        return
    changes = tree.find("Changes")
    for add in changes.children if changes is not None else []:
        if add.tag != "Add":
            continue
        kind = _text(add, "FolderHierarchy", "Type")
        name = _text(add, "FolderHierarchy", "DisplayName")
        role = _EAS_ROLE_OF_TYPE.get(kind) or _ROLE_OF_NAME.get(name)
        if role:
            roles[_text(add, "FolderHierarchy", "ServerId")] = role


def _invite_uids(records: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """``uid -> invite fixture`` for every invitation mail the window's EAS responses add to an
    Inbox (an invitation in Sent Items is the organizer's own copy: no placement comes of it)."""
    found: dict[str, dict[str, Any]] = {}
    roles: dict[str, str] = {}
    for record in records:
        if record.get("proto") != "EAS":
            continue
        tree = _tree(record.get("response"))
        learn_eas_roles(tree, roles)
        for cid, add in collection_adds(tree):
            spec = fixtures_of_add(add, {})
            if (
                spec is not None
                and spec["kind"] == "invite"
                and not spec.get("reply")
                and roles.get(cid, "inbox") == "inbox"
            ):
                found.setdefault(spec["uid"], spec)
    return found


def collection_adds(tree: Element | None) -> list[tuple[str, Element]]:
    """``(CollectionId, Add)`` of every Add in a Sync response."""
    out: list[tuple[str, Element]] = []
    if tree is None or tree.tag != "Sync":
        return out
    holder = tree.find("Collections")
    for collection in holder.children if holder is not None else []:
        cid = _text(collection, "AirSync", "CollectionId")
        commands = collection.find("Commands")
        for command in commands.children if commands is not None else []:
            if command.tag == "Add":
                out.append((cid, command))
    return out


# --------------------------------------------------------------------------- #
# Expectations, derived from the recorded response
# --------------------------------------------------------------------------- #


def expectations(record: dict[str, Any], tree: Element | None) -> dict[str, Any] | None:
    """``replay.xpath`` checks for one step, taken from what the device was told."""
    checks: list[dict[str, Any]] = []
    cmd = (record.get("eas") or {}).get("cmd")
    if cmd == "Sync" and tree is not None:
        adds = len(collection_adds(tree))
        if adds:
            checks.append({"path": "//AirSync:Add", "count": adds})
    elif cmd == "MeetingResponse" and tree is not None:
        results = [c for c in tree.children if c.tag == "Result"]
        checks.append({"path": "//MeetingResponse:Result", "count": len(results)})
        checks.append({"path": "//MeetingResponse:Result/MeetingResponse:Status", "equals": "1"})
    elif cmd == "FolderSync" and tree is not None:
        changes = tree.find("Changes")
        added = [c for c in (changes.children if changes is not None else []) if c.tag == "Add"]
        if added:
            checks.append({"path": "//FolderHierarchy:Add[FolderHierarchy:Type='2']", "count": 1})
    elif cmd == "Search" and tree is not None:
        total = _text(tree, "Search", "Total")
        if total:
            checks.append({"path": "//Search:Total", "equals": total})
    return {"xpath": checks} if checks else None


# --------------------------------------------------------------------------- #
# Building one transcript
# --------------------------------------------------------------------------- #


def build_sequence(
    sequence: Sequence, raw: list[dict[str, Any]], sanitiser: Sanitiser
) -> tuple[list[str], dict[str, int]]:
    flags_before = sanitiser.flags_dropped
    records = [sanitiser.record(r) for r in raw]
    dropped_flags = sanitiser.flags_dropped - flags_before
    records = drop_unknown_refs(records)
    people = galify(records)
    if sequence.rebase:
        rebase_ews(records)
    lines: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    stats = {"steps": 0, "fixtures": 0}
    #: An invitation's calendar placement is made by delivering the invitation: the invite fixture
    #: goes before the earliest step that shows either the mail or the placement.
    invite_uids = _invite_uids(records)
    created_ids = {
        i
        for r in records
        if "CreateItem" in _ops(r)
        for i in _EWS_REF.findall((r.get("response") or {}).get("text") or "")
    }
    delivered_invites: set[str] = set()
    folder_names: dict[str, str] = {}
    eas_roles: dict[str, str] = {}
    counter = 0
    for stamp, record in enumerate(records, start=1):
        record["ts"] = f"2026-07-31T10:00:00.{stamp:03d}+00:00"
        tree = _tree(record.get("response")) if record.get("proto") == "EAS" else None
        learn_eas_roles(tree, eas_roles)
        for cid, add in collection_adds(tree):
            server_id = _text(add, "AirSync", "ServerId")
            if (cid, server_id) in seen:
                continue
            seen.add((cid, server_id))
            spec = fixtures_of_add(add, invite_uids)
            if spec is None:
                continue
            if spec["kind"] == "invite" and not spec.get("reply"):
                delivered_invites.add(spec["uid"])
            elif spec["kind"] == "placement":
                if spec["uid"] in delivered_invites:
                    continue
                delivered_invites.add(spec["uid"])
                spec = invite_uids[spec["uid"]]
            counter += 1
            role = eas_roles.get(cid, "inbox")
            if spec["kind"] == "invite" and role != "inbox":
                # an organizer's sent copy: a message, not a delivery that places an event
                spec = {
                    "kind": "mail",
                    "subject": spec["summary"],
                    "from": spec["organizer"],
                    "date": spec["date"],
                }
            if spec["kind"] in ("mail", "invite"):
                spec["message_id"] = f"<fixture-{counter}@example.test>"
                if role != "inbox":
                    spec["folder"] = role
            lines.append({"fixture": spec})
            stats["fixtures"] += 1
        if record.get("proto") == "EWS":
            learn_folder_names((record.get("response") or {}).get("text") or "", folder_names)
        if record.get("proto") == "EWS" and "SyncFolderItems" in _ops(record):
            request_text = (record.get("request") or {}).get("text") or ""
            folder_id = next(iter(_SYNC_FOLDER.findall(request_text)), "")
            for item_id, spec in ews_fixtures(
                (record.get("response") or {}).get("text") or "",
                created_ids,
                folder_names.get(folder_id, ""),
            ):
                if ("ews", item_id) in seen:
                    continue
                seen.add(("ews", item_id))
                counter += 1
                if spec["kind"] == "mail":
                    spec["message_id"] = f"<fixture-{counter}@example.test>"
                lines.append({"fixture": spec})
                stats["fixtures"] += 1
        found = expectations(record, tree)
        if found:
            record["replay"] = found
        lines.append(record)
        stats["steps"] += 1
    sources = sorted({f"capture {sequence.date}"})
    meta = {
        "transcript": {
            "name": sequence.name,
            "synthetic": False,
            "client": sequence.client,
            "mirrors": sequence.mirrors,
            "description": sequence.description,
            "sources": sources,
            "captured": f"{sequence.date}T{sequence.t0}Z..{sequence.t1}Z",
            "sanitised": True,
            "notes": " ".join(
                part
                for part in (
                    sequence.notes,
                    f"{dropped_flags} recorded email:Flag element(s) removed (follow-up flags "
                    "cannot be reproduced by the fixtures)."
                    if dropped_flags
                    else "",
                    "Long polls (Ping, GetStreamingEvents, held Syncs) are not included; "
                    f"{len(raw) - len(records)} EWS record(s) that depend on state from before "
                    "the window were dropped.",
                )
                if part
            ),
            **({"mailboxes": sorted(people), "display_names": people} if people else {}),
        }
    }
    out = [json.dumps(meta, ensure_ascii=False, separators=(",", ":"))]
    out += [json.dumps(line, ensure_ascii=False, separators=(",", ":")) for line in lines]
    return out, stats


# --------------------------------------------------------------------------- #
# The leak gate
# --------------------------------------------------------------------------- #


def framing_tokens(files: dict[str, list[str]]) -> set[str]:
    """The vocabulary of the formats themselves: record keys, header names, the client strings the
    sanitiser leaves alone, XML tag and attribute names, our own metadata and expectations. A word
    here is not personal data, so it is never forbidden (a person named "Mail" is the accepted
    cost)."""
    from lxml import etree  # ty: ignore[unresolved-import]

    parser = etree.XMLParser(resolve_entities=False, no_network=True)
    found: set[str] = set()

    def keys(value: Any) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                found.update(leakcheck.tokens_of_text(str(key)))
                keys(item)
        elif isinstance(value, list):
            for item in value:
                keys(item)

    for lines in files.values():
        for line in lines:
            record = json.loads(line)
            keys(record)
            if "transcript" in record or "replay" in record:
                for text in leakcheck.strings_of_record(
                    record if "transcript" in record else {"replay": record["replay"]}
                ):
                    found.update(leakcheck.tokens_of_text(text))
            if "fixture" in record:
                spec = record["fixture"]
                for key in ("kind", "date", "start", "end", "read", "method", "partstat", "folder"):
                    found.update(leakcheck.tokens_of_text(str(spec.get(key, ""))))
                continue
            for key in ("proto", "method", "path", "user_agent", "mailbox", "ts", "status"):
                found.update(leakcheck.tokens_of_text(str(record.get(key, ""))))
            for key in ("eas", "ews"):
                for sub, value in (record.get(key) or {}).items():
                    if sub != "device_id":
                        found.update(leakcheck.tokens_of_text(str(value)))
            for name, value in (record.get("request_headers") or {}).items():
                found.update(leakcheck.tokens_of_text(f"{name} {value}"))
            for key in ("request", "response"):
                body = record.get(key) or {}
                text = body.get("xml") or body.get("text")
                if not text:
                    continue
                root = etree.fromstring(text.encode("utf-8"), parser)
                for node in root.iter():
                    if isinstance(node.tag, str):
                        found.update(leakcheck.tokens_of_text(etree.QName(node).localname))
                        for attr, value in node.attrib.items():
                            found.update(leakcheck.tokens_of_text(attr))
                            if attr not in {"Id", "ChangeKey", "RootItemId", "RootItemChangeKey"}:
                                found.update(leakcheck.tokens_of_text(value))
    return found


def forbidden_tokens(
    sanitiser: Sanitiser, files: dict[str, list[str]], identity: set[str]
) -> set[str]:
    originals: set[str] = set()
    for value in sanitiser.originals:
        originals |= leakcheck.tokens_of_text(value)
    structural: set[str] = set()
    for value in sanitiser.structural:
        structural |= leakcheck.tokens_of_text(value)
    allowed = structural | set(PLACEHOLDER_WORDS) | framing_tokens(files)
    found = {token for token in originals - allowed if token not in _protocol_words()}
    return found | {token.lower() for token in identity}


def _protocol_words() -> set[str]:
    return {
        "true",
        "false",
        "null",
        "none",
        "the",
        "and",
        "for",
        "with",
        "this",
        "that",
        "from",
        "have",
        "not",
        "you",
        "your",
        "are",
        "was",
    }


class LeakError(SystemExit):
    pass


def gate(files: dict[str, list[str]], forbidden: set[str]) -> None:
    """Refuse to continue when a sanitised transcript still holds a forbidden token."""
    problems: list[str] = []
    for name, lines in files.items():
        for token in sorted(leakcheck.tokens_of_lines(lines) & forbidden):
            problems.append(f"{name}: a forbidden token survives (length {len(token)})")
    if problems:
        raise LeakError(
            "leak gate: nothing written.\n"
            + "\n".join(problems[:40])
            + f"\n({len(problems)} problem(s); extend the sanitiser, do not weaken the gate)"
        )


def write_all(
    captures: dict[str, list[dict[str, Any]]],
    out_dir: Path,
    *,
    salt: bytes | None = None,
    hashes_path: Path | None = None,
) -> dict[str, dict[str, int]]:
    """Write the transcripts; with ``hashes_path`` also the forbidden-hash list (kept private)."""
    mailbox = captured_mailbox(captures)
    sanitiser = Sanitiser(mailbox)
    files: dict[str, list[str]] = {}
    stats: dict[str, dict[str, int]] = {}
    for sequence in SEQUENCES:
        lines, count = build_sequence(sequence, select(sequence, captures), sanitiser)
        files[f"{sequence.name}.jsonl"] = lines
        stats[sequence.name] = count
    identity = identity_tokens(mailbox, captured_hosts(captures, mailbox))
    forbidden = forbidden_tokens(sanitiser, files, identity)
    gate(files, forbidden)
    out_dir.mkdir(parents=True, exist_ok=True)
    for name, lines in files.items():
        (out_dir / name).write_text("\n".join(lines) + "\n", encoding="utf-8")
    if hashes_path is not None:
        if salt is None and hashes_path.exists():
            salt = bytes.fromhex(json.loads(hashes_path.read_text("utf-8"))["salt"])  # stable
        salt = salt if salt is not None else secrets.token_bytes(16)
        hashes = sorted({leakcheck.hash_token(token, salt) for token in forbidden})
        hashes_path.write_text(
            json.dumps(
                {"salt": salt.hex(), "iterations": leakcheck.ITERATIONS, "hashes": hashes},
                indent=0,
            )
            + "\n",
            encoding="utf-8",
        )
    return stats


async def verify(out_dir: Path) -> list[str]:
    from replay.runner import replay
    from replay.transcript import discover, load_transcript

    failures: list[str] = []
    for path in discover(out_dir):
        with tempfile.TemporaryDirectory(prefix="replay-real-") as scratch:
            report = await replay(load_transcript(path), Path(scratch))
        if not report.ok:
            failures.append(report.format_failure())
    return failures


def check(captures: dict[str, list[dict[str, Any]]], committed: Path) -> int:
    """0 when regenerating reproduces ``committed`` byte for byte (with its salt), else 1."""
    with tempfile.TemporaryDirectory(prefix="real-corpus-check-") as scratch:
        fresh = Path(scratch)
        write_all(captures, fresh)
        differing = [
            path.name
            for path in sorted(fresh.iterdir())
            if not (committed / path.name).exists()
            or (committed / path.name).read_bytes() != path.read_bytes()
        ]
    if differing:
        print("the committed real corpus differs from a regeneration:", ", ".join(differing))
        print(
            "regenerate with: PYTHONPATH=tests/support:tests/device uv run python -m "
            "replay.make_real_corpus CAPTURES"
        )
        return 1
    print("the committed real corpus equals a regeneration")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument(
        "captures", type=Path, help="directory of the raw capture-mode .jsonl files"
    )
    parser.add_argument("--out", type=Path, default=REAL_DIR)
    parser.add_argument(
        "--mailbox", help="the captured mailbox to use when the captures name more than one"
    )
    parser.add_argument(
        "--hashes",
        type=Path,
        help="also write the salted forbidden-hash list here (keep it outside the repository; "
        "a file already there keeps its salt)",
    )
    parser.add_argument("--verify", action="store_true", help="replay the written files")
    parser.add_argument(
        "--check",
        action="store_true",
        help="write nothing: regenerate into a temp dir and fail if it differs from --out "
        "(the real-corpus drift guard; needs the raw capture, so it is a manual step)",
    )
    args = parser.parse_args()
    captures = load_capture(args.captures, args.mailbox)
    if not captures:
        raise SystemExit(f"no {CAPTURE_GLOB} files in {args.captures}")
    if args.check:
        raise SystemExit(check(captures, args.out))
    stats = write_all(captures, args.out, hashes_path=args.hashes)
    for name, count in stats.items():
        size = os.path.getsize(args.out / f"{name}.jsonl")
        print(f"wrote {name}: {count['steps']} steps, {count['fixtures']} fixtures, {size} bytes")
    if args.verify:
        failures = asyncio.run(verify(args.out))
        if failures:
            raise SystemExit("\n".join(failures))
        print("verified: every real transcript replays clean")


if __name__ == "__main__":
    main()
