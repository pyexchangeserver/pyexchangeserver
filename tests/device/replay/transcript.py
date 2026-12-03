r"""The transcript format: capture-mode JSONL (``trafficcapture.py``), plus three replay-only lines.

A transcript is a ``.jsonl`` file, one JSON object per line, in the order the requests were made.
Its request/response lines are **exactly** the records capture mode writes
(``PYEXCHANGE_CAPTURE_MAILBOXES``), so a recording copied off the
server is a transcript as it stands::

    {"v":1, "ts":"..", "mailbox":"user-a@example.org", "proto":"EAS"|"EWS"|"AUTOD",
     "method":"POST", "path":"/Microsoft-Server-ActiveSync", "query":"<base64 or Cmd=..>",
     "status":200, "user_agent":"Apple-iPhone17C2/2306.84",
     "eas":{"cmd":"Sync", "device_id":"..", "device_type":"iPhone", "protocol_version":"16.1"},
     "ews":{"ops":["GetFolder"], "request_server_version":"Exchange2007_SP1", ...},
     "request_headers":{..}, "request":<body>, "response":<body>, ...}

``<body>`` is ``{"size", "wbxml_b64", "xml"}`` for EAS and ``{"size", "text"}`` for EWS and
Autodiscover. What the replay reads from a record:

* ``mailbox`` -- who made the request. Each distinct mailbox is provisioned on the fresh server (a
  fixed throwaway password; the recording never holds credentials, the harness adds Basic auth).
* ``method`` / ``path`` / ``query`` / ``request_headers`` / ``request`` -- the request, sent as
  recorded (after id substitution). An EAS body is taken from ``wbxml_b64``; if that is absent the
  ``xml`` form is encoded instead, so a transcript can be written or edited by hand (delete
  ``wbxml_b64`` of the request you edit, the replay then encodes your ``xml``).
* ``status`` and ``response`` -- what the original server answered: the replay asserts the live HTTP
  status, and the EAS ``Status`` / EWS ``ResponseClass``+``ResponseCode`` values, are the same.
* ``method: "OPTIONS"`` is allowed although capture mode never records it (the server does not
  authenticate OPTIONS): it replays as a plain OPTIONS request with no body.

Three line kinds that capture mode never writes (a recording needs none of them):

* ``# ...`` and blank lines are comments.
* ``{"transcript": {...}}`` -- metadata: ``name``, ``synthetic`` (bool), ``mirrors`` (the Apple
  client shape it imitates), ``sources`` (documents or captures it is based on), ``description``,
  ``mailboxes`` (extra mailboxes to provision). A synthetic transcript must say so and cite sources
  (``tests/device/replay/test_replay.py`` enforces this for the corpus).
* ``{"fixture": {"kind": ..., ...}}`` -- a server-side event applied at that point of the replay:
  mail delivered, an event/contact/task/note created. Lines before the first request build the
  starting mailbox; later ones are things that happened while the device was connected (an invite
  arriving). See :mod:`replay.fixtures` for the kinds. This is how a real run's "SRV inject" steps
  are expressed.

Any request/response line may also carry ``"replay": {...}`` -- optional explicit expectations,
checked on the live response in addition to the always-on checks::

    "replay": {
      "http": 200,                       # expected live HTTP status (default: the recorded one)
      "check_status": true,              # compare EAS Status / EWS ResponseClass (default true)
      "xpath": [        # on the live response. Prefixes: EAS = the code-page names (AirSync,
                        # Email, ...), EWS = m: t: soap:. Checks: equals exists count contains
                        # matches (a regex)
        {"path": "//AirSync:Collection/AirSync:Status", "equals": "1"},
        {"path": "//AirSync:Add", "count": 2},
        {"path": "//Email:Subject", "contains": "Welcome"},
        {"path": "//Email:MeetingRequest", "exists": false}
      ]
    }
"""

from __future__ import annotations

import base64
import binascii
import json
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from lxml import etree  # ty: ignore[unresolved-import]  (no stubs; compiled module)

from pyexchangeserver.eas.wbxml import Element, WbxmlError, decode, encode

CORPUS_DIR = Path(__file__).parent / "corpus"
RECORD_PROTOS = ("EAS", "EWS", "AUTOD")

_XML_PARSER = etree.XMLParser(resolve_entities=False, no_network=True, remove_comments=True)


class TranscriptError(ValueError):
    """A transcript file that cannot be replayed (bad JSON, unreadable body, ...)."""


# --------------------------------------------------------------------------- #
# EAS: decoded-XML form <-> Element tree
# --------------------------------------------------------------------------- #


def xml_to_element(text: str) -> Element:
    """Parse the capture's namespace-per-code-page XML (``xmlns:AirSync="AirSync"``) to a tree.

    The inverse of ``trafficcapture.eas_to_xml``: the XML namespace *is* the code-page name, and
    ``opaque="base64"`` marks WBXML OPAQUE data. Whitespace-only text between children is layout.
    """
    try:
        root = etree.fromstring(text.encode("utf-8"), _XML_PARSER)
    except etree.XMLSyntaxError as exc:
        raise TranscriptError(f"EAS xml is not well-formed: {exc}") from exc

    def convert(node: Any) -> Element:
        qname = etree.QName(node)
        if qname.namespace is None:
            raise TranscriptError(f"EAS xml element <{qname.localname}> has no namespace")
        element = Element(qname.namespace, qname.localname)
        text_value = node.text
        if node.get("opaque") == "base64":
            try:
                element.data = base64.b64decode(text_value or "", validate=True)
            except binascii.Error as exc:
                raise TranscriptError(f"bad base64 in <{qname.localname}>: {exc}") from exc
        elif len(node):
            if text_value is not None and text_value.strip():
                element.text = text_value.strip()
        elif text_value is not None:
            element.text = text_value
        for child in node:
            element.children.append(convert(child))
        return element

    return convert(root)


def element_to_wbxml(tree: Element) -> bytes:
    try:
        return encode(tree)
    except (KeyError, WbxmlError) as exc:
        raise TranscriptError(f"EAS xml cannot be encoded as WBXML: {exc!r}") from exc


def _eas_body(body: dict[str, Any], what: str) -> tuple[bytes | None, Element | None]:
    """``(wbxml bytes, tree)`` of a recorded EAS body; either may be None if unavailable."""
    wbxml: bytes | None = None
    tree: Element | None = None
    encoded = body.get("wbxml_b64")
    if encoded is not None:
        try:
            wbxml = base64.b64decode(encoded, validate=True)
        except binascii.Error as exc:
            raise TranscriptError(f"{what}: wbxml_b64 is not base64: {exc}") from exc
        if body.get("truncated"):
            wbxml = None  # cut at the capture size cap: not a message
        elif wbxml:
            try:
                tree = decode(wbxml)
            except WbxmlError:
                tree = None  # a deliberately malformed body replays as raw bytes
        else:
            wbxml = b""
    elif body.get("xml"):
        tree = xml_to_element(body["xml"])
        wbxml = element_to_wbxml(tree)
    elif not body.get("size"):
        wbxml = b""  # an empty body
    return wbxml, tree


# --------------------------------------------------------------------------- #
# The model
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Fixture:
    """A server-side event at this point of the replay (see :mod:`replay.fixtures`)."""

    line: int
    spec: dict[str, Any]


@dataclass(frozen=True)
class Step:
    """One recorded request/response pair."""

    number: int  # 1-based among the transcript's steps
    line: int  # 1-based line in the file
    record: dict[str, Any]
    proto: str
    mailbox: str
    method: str
    path: str
    query: str
    status: int
    request_headers: dict[str, str]
    #: The request body to send (EAS: WBXML; EWS/Autodiscover: UTF-8 text); None = unavailable.
    request_body: bytes | None
    #: EAS only: the decoded request tree, for id substitution. None for an undecodable body.
    request_tree: Element | None
    #: The recorded response, decoded for comparison; None when the recording did not keep it.
    response_tree: Element | None
    response_text: str | None
    replay: dict[str, Any]

    @property
    def device_id(self) -> str:
        return str((self.record.get("eas") or {}).get("device_id") or "")

    @property
    def command(self) -> str:
        """The EAS command, or the EWS operation name(s), for messages."""
        if self.proto == "EAS":
            return str((self.record.get("eas") or {}).get("cmd") or "?")
        if self.proto == "EWS":
            return "+".join((self.record.get("ews") or {}).get("ops") or ["?"])
        return self.proto

    @property
    def label(self) -> str:
        return f"step {self.number} (line {self.line}: {self.proto} {self.command})"


@dataclass(frozen=True)
class Transcript:
    path: Path
    meta: dict[str, Any]
    entries: tuple[Step | Fixture, ...]
    mailboxes: tuple[str, ...] = field(default=())

    @property
    def name(self) -> str:
        return str(self.meta.get("name") or self.path.stem)

    @property
    def steps(self) -> list[Step]:
        return [entry for entry in self.entries if isinstance(entry, Step)]


# --------------------------------------------------------------------------- #
# Loading
# --------------------------------------------------------------------------- #


def discover(directory: Path = CORPUS_DIR) -> list[Path]:
    """Every ``*.jsonl`` transcript in ``directory``, sorted."""
    return sorted(directory.glob("*.jsonl"))


def _headers(record: dict[str, Any]) -> dict[str, str]:
    raw = record.get("request_headers") or {}
    if not isinstance(raw, dict):
        raise TranscriptError("request_headers must be an object")
    return {str(name): str(value) for name, value in raw.items()}


def _step(record: dict[str, Any], number: int, line: int, where: str) -> Step:
    proto = record.get("proto")
    if proto not in RECORD_PROTOS:
        raise TranscriptError(f"{where}: proto must be one of {RECORD_PROTOS}, got {proto!r}")
    method = str(record.get("method") or "POST").upper()
    mailbox = str(record.get("mailbox") or "").strip().lower()
    if not mailbox:
        raise TranscriptError(f"{where}: record has no mailbox")
    path = record.get("path")
    if not isinstance(path, str) or not path.startswith("/"):
        raise TranscriptError(f"{where}: record has no usable path")
    status = record.get("status")
    if not isinstance(status, int):
        raise TranscriptError(f"{where}: record has no integer status")
    request = record.get("request") or {}
    response = record.get("response") or {}
    request_body: bytes | None
    request_tree: Element | None = None
    response_tree: Element | None = None
    response_text: str | None = None
    if method == "OPTIONS":
        request_body = b""
    elif proto == "EAS":
        request_body, request_tree = _eas_body(request, f"{where} request")
        _, response_tree = _eas_body(response, f"{where} response")
    else:
        text = request.get("text")
        if request.get("truncated") or request.get("text_withheld"):
            text = None
        request_body = text.encode("utf-8") if isinstance(text, str) else None
        if request_body is None and not request.get("size"):
            request_body = b""
        reply = response.get("text")
        response_text = reply if isinstance(reply, str) and not response.get("truncated") else None
    replay = record.get("replay") or {}
    if not isinstance(replay, dict):
        raise TranscriptError(f"{where}: 'replay' must be an object")
    return Step(
        number=number,
        line=line,
        record=record,
        proto=proto,
        mailbox=mailbox,
        method=method,
        path=path,
        query=str(record.get("query") or ""),
        status=status,
        request_headers=_headers(record),
        request_body=request_body,
        request_tree=request_tree,
        response_tree=response_tree,
        response_text=response_text,
        replay=replay,
    )


def iter_lines(text: str) -> Iterator[tuple[int, str]]:
    """``(line number, stripped line)`` of every non-blank, non-comment line."""
    for number, raw in enumerate(text.splitlines(), start=1):
        stripped = raw.strip()
        if stripped and not stripped.startswith("#"):
            yield number, stripped


def parse_transcript(text: str, path: Path) -> Transcript:
    """Parse transcript ``text`` (``path`` is only for messages and the default name)."""
    meta: dict[str, Any] = {}
    entries: list[Step | Fixture] = []
    mailboxes: list[str] = []
    steps = 0
    for number, line in iter_lines(text):
        where = f"{path.name}:{number}"
        try:
            record = json.loads(line)
        except json.JSONDecodeError as exc:
            raise TranscriptError(f"{where}: not valid JSON: {exc}") from exc
        if not isinstance(record, dict):
            raise TranscriptError(f"{where}: a line must be a JSON object")
        if "transcript" in record:
            if entries or meta:
                raise TranscriptError(f"{where}: the 'transcript' metadata line must come first")
            if not isinstance(record["transcript"], dict):
                raise TranscriptError(f"{where}: 'transcript' must be an object")
            meta = record["transcript"]
        elif "fixture" in record:
            spec = record["fixture"]
            if not isinstance(spec, dict) or "kind" not in spec:
                raise TranscriptError(f"{where}: 'fixture' must be an object with a 'kind'")
            entries.append(Fixture(line=number, spec=spec))
        else:
            steps += 1
            step = _step(record, steps, number, where)
            entries.append(step)
            if step.mailbox not in mailboxes:
                mailboxes.append(step.mailbox)
    for extra in meta.get("mailboxes") or []:
        address = str(extra).strip().lower()
        if address and address not in mailboxes:
            mailboxes.append(address)
    for entry in entries:
        if isinstance(entry, Fixture):
            target = str(entry.spec.get("mailbox") or "").strip().lower()
            if target and target not in mailboxes:
                mailboxes.append(target)
    if not any(isinstance(entry, Step) for entry in entries):
        raise TranscriptError(f"{path.name}: no request/response lines")
    return Transcript(path=path, meta=meta, entries=tuple(entries), mailboxes=tuple(mailboxes))


def load_transcript(path: Path) -> Transcript:
    return parse_transcript(path.read_text("utf-8"), path)


_SAFE_ID = re.compile(r"[^A-Za-z0-9_.-]+")


def transcript_id(path: Path) -> str:
    """A stable pytest id for a transcript file."""
    return _SAFE_ID.sub("-", path.stem)
