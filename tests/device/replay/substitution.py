r"""Threading dynamic values from earlier responses into later requests.

A transcript's requests carry values the server minted earlier in the same session: EAS SyncKeys,
folder (CollectionId) and item (ServerId) ids, the PolicyKey, attachment FileReferences; EWS
ItemId/FolderId and their ChangeKeys, SyncState, SubscriptionId. On a fresh server those values are
different (SyncKeys are even random per mint), and in a REAL recording they are values minted by the
live server the device talked to.

The design that handles both: **recorded -> live maps learned by aligning responses**. After each
step the recorded response (what the original server said) and the live response (what ours said)
are walked in parallel; wherever the recorded one holds an id-like value (a fixed table of
``(namespace, tag)`` pairs for EAS, element/attribute names for EWS) and the live one holds its
counterpart, ``recorded -> live`` is remembered. Before the next step is sent every id-like value in
its request is looked up in those maps. Because the lookup key is the *recorded* value, the layer
does not care that the original ids came from a different server -- only that the recorded request
repeats a value the recorded responses contained, which is true of any real session.

Alignment is by semantic identity, not position, wherever there is one (a folder by display name,
an item by subject/date/UID/..., a ``Collection`` by its mapped CollectionId); elements with no
identity (a ``Delete`` that is only an id) pair by position, and only when both sides have the same
number of them. When nothing aligns nothing is learned, the request goes out with the recorded
value, the server answers with an error status, and the runner's failure message lists the unmapped
values: the failure is loud, never silently wrong.

Scopes. Ids are only unique within a context, so some maps are keyed by a scope as well:

* SyncKey -- ``<device id>/<recorded CollectionId>`` (``<device id>/FolderSync`` for the hierarchy):
  the Inbox's key "5" is not the Calendar's "5".
* PolicyKey -- the device id. ChangeKey (EWS) -- the recorded Id of its own element.
* SyncState (EWS) -- the operation plus the recorded SyncFolderId. Everything else is global.
Each mailbox has its own :class:`Substitutions` (folder and item ids are per mailbox).

What is NOT substituted: ``"0"`` (the priming SyncKey), names (``DistinguishedFolderId`` ids like
``inbox``), and client-chosen values (``ClientId``). A value with no learned counterpart is left
alone (and reported in the step's notes), which is right for a constant and fails loudly for an id.
"""

from __future__ import annotations

import copy
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode

from lxml import etree  # ty: ignore[unresolved-import]  (no stubs; compiled module)

from pyexchangeserver.eas.query import EasQuery, EasQueryError, build_base64_query, parse_query
from pyexchangeserver.eas.wbxml import Element

# Kinds of dynamic value.
POLICY_KEY = "policy_key"
SYNC_KEY = "sync_key"
FOLDER_ID = "folder_id"
ITEM_ID = "item_id"
FILE_REFERENCE = "file_reference"
LONG_ID = "long_id"
CHANGE_KEY = "change_key"
ATTACHMENT_ID = "attachment_id"
SYNC_STATE = "sync_state"
SUBSCRIPTION_ID = "subscription_id"
WATERMARK = "watermark"

#: EAS leaf elements that hold a server-minted value: ``(code-page namespace, tag) -> kind``. The
#: same table drives learning (responses) and rewriting (requests). ServerId is a folder in the
#: hierarchy commands and an item everywhere else.
EAS_IDS: dict[tuple[str, str], str] = {
    ("Provision", "PolicyKey"): POLICY_KEY,
    ("FolderHierarchy", "SyncKey"): SYNC_KEY,
    ("AirSync", "SyncKey"): SYNC_KEY,
    ("FolderHierarchy", "ServerId"): FOLDER_ID,
    ("FolderHierarchy", "ParentId"): FOLDER_ID,
    ("AirSync", "CollectionId"): FOLDER_ID,
    ("GetItemEstimate", "CollectionId"): FOLDER_ID,
    ("MeetingResponse", "CollectionId"): FOLDER_ID,
    ("ItemOperations", "CollectionId"): FOLDER_ID,
    ("Ping", "Id"): FOLDER_ID,
    ("Ping", "Folder"): FOLDER_ID,  # a response's <Folder>5</Folder>; a request's has children
    ("Move", "SrcFldId"): FOLDER_ID,
    ("Move", "DstFldId"): FOLDER_ID,
    ("ComposeMail", "FolderId"): FOLDER_ID,
    ("AirSync", "ServerId"): ITEM_ID,
    ("MeetingResponse", "RequestId"): ITEM_ID,
    ("MeetingResponse", "CalendarId"): ITEM_ID,
    ("Move", "SrcMsgId"): ITEM_ID,
    ("Move", "DstMsgId"): ITEM_ID,
    ("ComposeMail", "ItemId"): ITEM_ID,
    ("AirSyncBase", "FileReference"): FILE_REFERENCE,
    ("ItemOperations", "LongId"): LONG_ID,
    ("Search", "LongId"): LONG_ID,
    ("ComposeMail", "LongId"): LONG_ID,
}

#: Query-string parameters ([MS-ASHTTP] 2.2.1.1.1.1) carrying a server-minted value.
EAS_QUERY_IDS: dict[str, str] = {
    "CollectionId": FOLDER_ID,
    "ItemId": ITEM_ID,
    "LongId": LONG_ID,
    "AttachmentName": FILE_REFERENCE,
}

#: EWS text elements holding a server-minted value (by local name).
EWS_TEXT_IDS: dict[str, str] = {
    "SyncState": SYNC_STATE,
    "SubscriptionId": SUBSCRIPTION_ID,
    "Watermark": WATERMARK,
}

#: Leaf elements whose text identifies WHAT an element is (not which instance the server minted),
#: used to pair a recorded element with its live counterpart.
IDENTITY_TAGS = frozenset(
    {
        "Subject",
        "DisplayName",
        "FileAs",
        "ClientId",
        "StartTime",
        "DateReceived",
        "DateTimeReceived",
        "UID",
        "FirstName",
        "LastName",
        "GivenName",
        "Surname",
        "MessageClass",
        "ItemClass",
        "FolderClass",
        "CompleteName",
    }
)
_IDENTITY_DEPTH = 4

#: Elements whose children are paired by position when there are equally many of them even if their
#: identities disagree: a response lists the request's Collections in the request's order.
_POSITIONAL_TAGS = frozenset({"Collection"})


class Substitutions:
    """The ``recorded -> live`` maps of one mailbox (see the module docstring)."""

    def __init__(self) -> None:
        self._maps: dict[tuple[str, str], dict[str, str]] = {}

    # -- the maps -----------------------------------------------------------------------------

    def learn(self, kind: str, scope: str, recorded: str, live: str) -> None:
        if recorded and live:
            self._maps.setdefault((kind, scope), {})[recorded] = live

    def lookup(self, kind: str, scope: str, recorded: str) -> str | None:
        return self._maps.get((kind, scope), {}).get(recorded)

    def count(self, kind: str | None = None) -> int:
        """How many values are mapped (of ``kind``, or in total) -- for tests and messages."""
        return sum(len(m) for (k, _), m in self._maps.items() if kind in (None, k))

    # -- generic alignment ----------------------------------------------------------------------

    def _pair_group[Node](
        self,
        recorded: Sequence[Node],
        live: Sequence[Node],
        identity: Callable[[Node, bool], str | None],
        positional_ok: bool,
    ) -> Iterator[tuple[Node, Node]]:
        """Pair same-named siblings: by identity first, then (equal counts only) by position."""
        if len(recorded) == 1 == len(live):
            yield recorded[0], live[0]
            return
        rec_ids = [identity(node, True) for node in recorded]
        live_ids = [identity(node, False) for node in live]
        taken: set[int] = set()
        paired: set[int] = set()
        for i, rec_id in enumerate(rec_ids):
            if rec_id is None:
                continue
            for j, live_id in enumerate(live_ids):
                if j not in taken and live_id == rec_id:
                    taken.add(j)
                    paired.add(i)
                    yield recorded[i], live[j]
                    break
        rest_rec = [i for i in range(len(recorded)) if i not in paired]
        rest_live = [j for j in range(len(live)) if j not in taken]
        if len(rest_rec) == len(rest_live):
            for i, j in zip(rest_rec, rest_live, strict=True):
                if positional_ok or rec_ids[i] is None or live_ids[j] is None:
                    yield recorded[i], live[j]

    # ------------------------------------------------------------------------------------------
    # EAS
    # ------------------------------------------------------------------------------------------

    def _eas_identity(self, element: Element, recorded_side: bool) -> str | None:
        if element.tag == "Collection":
            cid = element.find("CollectionId")
            if cid is None or not cid.text:
                return None
            value = cid.text
            if recorded_side:
                value = self.lookup(FOLDER_ID, "", value) or value
            return f"collection:{value}"
        parts: list[str] = []
        level = [element]
        for _ in range(_IDENTITY_DEPTH):
            following: list[Element] = []
            for node in level:
                if node.tag in IDENTITY_TAGS and node.text and not node.children:
                    parts.append(f"{node.tag}={node.text}")
                following.extend(node.children)
            level = following
        # Sorted: the same fields at a different depth or order (a server that nests UID inside a
        # block another put beside it) are still the same element.
        return "|".join(sorted(parts)) or None

    def _eas_pairs(self, recorded: Element, live: Element) -> Iterator[tuple[Element, Element]]:
        live_by: dict[tuple[str, str], list[Element]] = {}
        for child in live.children:
            live_by.setdefault((child.ns, child.tag), []).append(child)
        rec_by: dict[tuple[str, str], list[Element]] = {}
        for child in recorded.children:
            rec_by.setdefault((child.ns, child.tag), []).append(child)
        for key, rec_group in rec_by.items():
            yield from self._pair_group(
                rec_group,
                live_by.get(key, []),
                self._eas_identity,
                key[1] in _POSITIONAL_TAGS,
            )

    def learn_eas(self, recorded: Element, live: Element, device: str) -> None:
        """Align a recorded EAS response with the live one and remember the id pairs."""
        if (recorded.ns, recorded.tag) != (live.ns, live.tag):
            return
        base = "FolderSync" if recorded.ns == "FolderHierarchy" else ""
        self._learn_eas_node(recorded, live, device, base)

    def _learn_eas_node(
        self, recorded: Element, live: Element, device: str, collection: str
    ) -> None:
        kind = EAS_IDS.get((recorded.ns, recorded.tag))
        if kind is not None and recorded.text and live.text and not recorded.children:
            self.learn(kind, self._eas_scope(kind, device, collection), recorded.text, live.text)
            return
        if recorded.tag == "Collection":
            cid = recorded.find("CollectionId")
            if cid is not None and cid.text:
                collection = cid.text
        for rec_child, live_child in self._eas_pairs(recorded, live):
            self._learn_eas_node(rec_child, live_child, device, collection)

    @staticmethod
    def _eas_scope(kind: str, device: str, collection: str) -> str:
        if kind == SYNC_KEY:
            return f"{device}/{collection}"
        if kind == POLICY_KEY:
            return device
        return ""

    def rewrite_eas_tree(self, tree: Element, device: str, notes: list[str]) -> bool:
        """Replace every recorded id in a request tree (in place) by its live counterpart.

        Returns True when anything changed. Values with no counterpart are noted, not touched.
        """
        base = "FolderSync" if tree.ns == "FolderHierarchy" else ""
        return self._rewrite_eas_node(tree, device, base, notes)

    def _rewrite_eas_node(
        self, element: Element, device: str, collection: str, notes: list[str]
    ) -> bool:
        changed = False
        kind = EAS_IDS.get((element.ns, element.tag))
        if kind is not None and element.text and not element.children:
            changed |= self._rewrite_value(
                kind,
                self._eas_scope(kind, device, collection),
                element.text,
                lambda value: setattr(element, "text", value),
                f"{element.ns}:{element.tag}",
                notes,
            )
            return changed
        if element.tag == "Collection":
            cid = element.find("CollectionId")
            if cid is not None and cid.text:
                collection = cid.text  # the RECORDED id: read before the children are rewritten
        for child in element.children:
            changed |= self._rewrite_eas_node(child, device, collection, notes)
        return changed

    def _rewrite_value(
        self,
        kind: str,
        scope: str,
        value: str,
        assign: Callable[[str], object],
        where: str,
        notes: list[str],
    ) -> bool:
        if kind == SYNC_KEY and value == "0":
            return False
        live = self.lookup(kind, scope, value)
        if live is None:
            if value not in ("", "0"):
                notes.append(f"{where}: no live counterpart for recorded {kind} {value!r}")
            return False
        if live == value:
            return False
        assign(live)
        return True

    def rewrite_eas_query(
        self, query: str, device: str, notes: list[str]
    ) -> tuple[str, str | None]:
        """``(query string, device id)``: the request URI query with recorded ids replaced.

        The base64 form is rebuilt from its decoded fields only when something changes, so an
        untouched query goes out byte-for-byte as recorded.
        """
        try:
            parsed = parse_query(query)
        except EasQueryError:
            return query, None
        device = parsed.device_id or device
        changed = False
        if parsed.policy_key:
            replaced = self.lookup(POLICY_KEY, device, str(parsed.policy_key))
            if replaced is not None and replaced != str(parsed.policy_key):
                try:
                    parsed.policy_key = int(replaced)
                    changed = True
                except ValueError:
                    notes.append(f"query: live PolicyKey {replaced!r} is not an integer")
        for name, kind in EAS_QUERY_IDS.items():
            value = parsed.params.get(name)
            if value:

                def assign(new: str, name: str = name, parsed: EasQuery = parsed) -> None:
                    parsed.params[name] = new

                changed |= self._rewrite_value(kind, "", value, assign, f"query {name}", notes)
        if not changed:
            return query, device
        if any(part.split("=", 1)[0].lower() == "cmd" for part in query.split("&")):
            fixed = ("cmd", "deviceid", "devicetype")
            rebuilt = [
                (key, value if key.lower() in fixed else parsed.params.get(key, value))
                for key, value in parse_qsl(query, keep_blank_values=True)
            ]
            return urlencode(rebuilt), device
        return quote(build_base64_query(parsed), safe=""), device

    def rewrite_policy_header(self, value: str, device: str) -> str:
        replaced = self.lookup(POLICY_KEY, device, value.strip())
        return replaced if replaced is not None else value

    # ------------------------------------------------------------------------------------------
    # EWS
    # ------------------------------------------------------------------------------------------

    @staticmethod
    def _local(node: Any) -> str:
        return etree.QName(node).localname

    @classmethod
    def _ews_scope(cls, request_root: Any) -> str:
        """The SyncState scope of a request: operation + the folder it syncs."""
        body = next((c for c in request_root if cls._local(c) == "Body"), None)
        operation = next(iter(body), None) if body is not None else None
        if operation is None or not isinstance(operation.tag, str):
            return ""
        name = cls._local(operation)
        folder = ""
        for node in operation.iter():
            if isinstance(node.tag, str) and cls._local(node) == "SyncFolderId":
                inner = next(iter(node), None)
                folder = (inner.get("Id") or "") if inner is not None else ""
        return f"{name}:{folder}"

    @classmethod
    def _ews_attr_kind(cls, local: str, attr: str) -> str | None:
        if attr == "Id":
            if local == "DistinguishedFolderId":
                return None  # a well-known NAME (inbox), not a minted id
            if local == "AttachmentId":
                return ATTACHMENT_ID
            if local.endswith("FolderId"):
                return FOLDER_ID
            if local.endswith("ItemId") or local == "RecurringMasterId":
                return ITEM_ID
            return None
        if attr == "RootItemId":
            return ITEM_ID
        return None

    @classmethod
    def _ews_identity(cls, node: Any, recorded_side: bool) -> str | None:  # noqa: ARG003
        parts: list[str] = []
        level = [node]
        for _ in range(_IDENTITY_DEPTH):
            following: list[Any] = []
            for item in level:
                if not isinstance(item.tag, str):
                    continue
                local = cls._local(item)
                if local in IDENTITY_TAGS and item.text and not len(item):
                    parts.append(f"{local}={item.text}")
                following.extend(item)
            level = following
        return "|".join(parts) or None

    def learn_ews(self, recorded_response: str, live_response: str, recorded_request: str) -> None:
        """Align a recorded EWS response with the live one and remember the id pairs."""
        try:
            rec_root = etree.fromstring(recorded_response.encode("utf-8"), _PARSER)
            live_root = etree.fromstring(live_response.encode("utf-8"), _PARSER)
            scope = (
                self._ews_scope(etree.fromstring(recorded_request.encode("utf-8"), _PARSER))
                if recorded_request
                else ""
            )
        except etree.XMLSyntaxError:
            return
        self._learn_ews_node(rec_root, live_root, scope)

    def _learn_ews_node(self, recorded: Any, live: Any, scope: str) -> None:
        local = self._local(recorded)
        for attr in ("Id", "RootItemId"):
            kind = self._ews_attr_kind(local, attr)
            rec_value, live_value = recorded.get(attr), live.get(attr)
            if kind is not None and rec_value and live_value:
                self.learn(kind, "", rec_value, live_value)
        for id_attr, key_attr in (("Id", "ChangeKey"), ("RootItemId", "RootItemChangeKey")):
            rec_key, live_key = recorded.get(key_attr), live.get(key_attr)
            if rec_key and live_key and recorded.get(id_attr):
                self.learn(CHANGE_KEY, recorded.get(id_attr), rec_key, live_key)
        kind = EWS_TEXT_IDS.get(local)
        if kind is not None and not len(recorded) and recorded.text and live.text:
            self.learn(kind, scope if kind == SYNC_STATE else "", recorded.text, live.text)
            return
        live_groups: dict[str, list[Any]] = {}
        for child in live:
            if isinstance(child.tag, str):
                live_groups.setdefault(child.tag, []).append(child)
        rec_groups: dict[str, list[Any]] = {}
        for child in recorded:
            if isinstance(child.tag, str):
                rec_groups.setdefault(child.tag, []).append(child)
        for tag, rec_group in rec_groups.items():
            for rec_child, live_child in self._pair_group(
                rec_group, live_groups.get(tag, []), self._ews_identity, False
            ):
                self._learn_ews_node(rec_child, live_child, scope)

    def rewrite_ews(self, request: str, notes: list[str]) -> tuple[str, bool]:
        """``(request XML, changed)``: the SOAP request with recorded ids replaced."""
        try:
            root = etree.fromstring(request.encode("utf-8"), _PARSER)
        except etree.XMLSyntaxError:
            return request, False
        scope = self._ews_scope(root)
        changed = False
        for node in root.iter():
            if not isinstance(node.tag, str):
                continue
            local = self._local(node)
            recorded_id = {a: node.get(a) for a in ("Id", "RootItemId")}
            for attr in ("Id", "RootItemId"):
                kind = self._ews_attr_kind(local, attr)
                value = node.get(attr)
                if kind is not None and value:

                    def assign(new: str, node: Any = node, attr: str = attr) -> None:
                        node.set(attr, new)

                    changed |= self._rewrite_value(
                        kind, "", value, assign, f"{local}@{attr}", notes
                    )
            for id_attr, key_attr in (("Id", "ChangeKey"), ("RootItemId", "RootItemChangeKey")):
                key = node.get(key_attr)
                owner = recorded_id.get(id_attr)
                if key and owner:

                    def assign_key(new: str, node: Any = node, key_attr: str = key_attr) -> None:
                        node.set(key_attr, new)

                    changed |= self._rewrite_value(
                        CHANGE_KEY, owner, key, assign_key, f"{local}@{key_attr}", notes
                    )
            kind = EWS_TEXT_IDS.get(local)
            if kind is not None and not len(node) and node.text:

                def assign_text(new: str, node: Any = node) -> None:
                    node.text = new

                changed |= self._rewrite_value(
                    kind,
                    scope if kind == SYNC_STATE else "",
                    node.text,
                    assign_text,
                    local,
                    notes,
                )
        if not changed:
            return request, False
        return etree.tostring(root, xml_declaration=True, encoding="utf-8").decode("utf-8"), True


_PARSER = etree.XMLParser(resolve_entities=False, no_network=True)


@dataclass
class SubstitutionSet:
    """One :class:`Substitutions` per mailbox, created on demand."""

    by_mailbox: dict[str, Substitutions] = field(default_factory=dict)

    def for_mailbox(self, mailbox: str) -> Substitutions:
        return self.by_mailbox.setdefault(mailbox, Substitutions())


def clone_tree(tree: Element) -> Element:
    return copy.deepcopy(tree)
