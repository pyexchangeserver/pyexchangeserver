"""Strict schema validation of every EAS and EWS response the test suite produces.

Catch, on every commit and without hardware, the class of bug where an Apple client rejects or
misreads what we send. Microsoft publishes XSDs for both
protocols (vendored under ``tests/schemas/``); this module validates responses against them.

* :func:`validate_ews` — a SOAP envelope: ``Header`` and ``Body`` children, each against the one
  compiled EWS schema set.
* :func:`validate_eas` — a WBXML body decoded by our own codec, turned into namespaced XML the way
  Microsoft's [MS-ASWBXML] decoder does (the code-page namespace *name* — ``AirSync``, ``Email2`` —
  is the XML namespace), and validated against the compiled EAS schema set.
* :func:`check_eas_opaque` — WBXML-level check the XSDs cannot express: binary-valued elements
  must be ``OPAQUE``, never ``STR_I`` text (the 2026-07-20 "iOS renders nothing" ConversationId
  bug class).

``tests/conftest.py`` installs :data:`HOOK` as an aiohttp middleware on every EAS/EWS app a test
builds, so each response is validated without editing the tests. Violations listed in
``tests/schemas/known_violations.py`` are suppressed (each names the bundle that owns the fix); any
other violation fails the test at teardown unless it carries ``@pytest.mark.no_schema_validation``.

Both validators return a list of :class:`Violation` (empty = valid) rather than raising, so callers
choose the policy. Schemas are compiled once per process and cached.
"""

from __future__ import annotations

import base64
import json
import os
import re
import threading
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Any

from aiohttp import web
from lxml import etree  # ty: ignore[unresolved-import]  (no stubs; compiled module)

from pyexchangeserver.eas.query import EasQueryError, parse_query
from pyexchangeserver.eas.transport import EAS_PATH
from pyexchangeserver.eas.wbxml import Element, WbxmlError, decode
from pyexchangeserver.ews.operations import REGISTRY as EWS_REGISTRY
from pyexchangeserver.ews.transport import EWS_PATH
from schemas.known_violations import KNOWN_VIOLATIONS, KnownViolation

SCHEMA_DIR = Path(__file__).parents[1] / "schemas"

_XS = "http://www.w3.org/2001/XMLSchema"
_XSQ = f"{{{_XS}}}"
_XML_NS = "http://www.w3.org/XML/1998/namespace"
NS_SOAP = "http://schemas.xmlsoap.org/soap/envelope/"
_EWS_TYPES = "http://schemas.microsoft.com/exchange/services/2006/types"
_EWS_MESSAGES = "http://schemas.microsoft.com/exchange/services/2006/messages"

# The XML namespace ("xml:lang" and friends) is referenced by the EWS XSDs; libxml2 has no built-in
# schema for it and the XSDs carry no location, so a minimal stand-in is supplied.
_XML_NS_SCHEMA = (
    f'<xs:schema xmlns:xs="{_XS}" targetNamespace="{_XML_NS}">'
    '<xs:attribute name="lang" type="xs:language"/>'
    '<xs:attribute name="base" type="xs:anyURI"/>'
    '<xs:attribute name="id" type="xs:ID"/>'
    '<xs:attribute name="space"><xs:simpleType><xs:restriction base="xs:NCName">'
    '<xs:enumeration value="default"/><xs:enumeration value="preserve"/>'
    "</xs:restriction></xs:simpleType></xs:attribute>"
    "</xs:schema>"
)

_PARSER = etree.XMLParser(resolve_entities=False, no_network=True)

# libxml2 is not documented as safe for concurrent validation through one schema object; serialise.
_LOCK = threading.Lock()


# --------------------------------------------------------------------------- #
# Results
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Violation:
    """One schema (or OPAQUE) violation in one response.

    ``context`` is the EAS command, or for EWS the name of the validated top-level element (e.g.
    ``GetFolderResponse``). ``path`` is the offending element's path with prefixes and positional
    indexes removed (``Sync/Collections/Collection/Commands/Add``) — stable enough to match in
    ``known_violations.py``.
    """

    proto: str
    context: str
    path: str
    message: str

    def __str__(self) -> str:
        return f"[{self.proto} {self.context}] {self.path}: {self.message}"


# --------------------------------------------------------------------------- #
# Schema composition (mirrors Microsoft's SchemaValidation.cs — see tests/schemas/README.md)
# --------------------------------------------------------------------------- #


def _compose(*schema_dirs: Path) -> etree._Element:
    """Build the master schema document for every ``*.xsd`` in ``schema_dirs``.

    Like Microsoft's loaders: ``xs:include`` is dropped and ``xs:import`` loses its
    ``schemaLocation`` (the files are grouped by ``targetNamespace`` instead), so one schema set
    holds everything. libxml2 additionally requires an ``xs:import`` for every namespace a
    document references, which the EAS XSDs omit, so namespace-only imports are injected in
    memory.
    """
    trees: dict[str, Any] = {}
    by_ns: dict[str, list[str]] = {}
    for path in sorted(p for schema_dir in schema_dirs for p in schema_dir.glob("*.xsd")):
        root = etree.parse(str(path), _PARSER).getroot()
        for include in root.findall(f"{_XSQ}include"):
            root.remove(include)
        for imp in root.findall(f"{_XSQ}import"):
            imp.attrib.pop("schemaLocation", None)
        trees[path.name] = root
        by_ns.setdefault(root.get("targetNamespace", ""), []).append(path.name)
    for root in trees.values():
        own = root.get("targetNamespace", "")
        declared = {imp.get("namespace") for imp in root.findall(f"{_XSQ}import")}
        position = 0
        for namespace in by_ns:
            if namespace != own and namespace not in declared:
                imp = etree.Element(f"{_XSQ}import")
                imp.set("namespace", namespace)
                root.insert(position, imp)
                position += 1

    class _Resolver(etree.Resolver):
        def resolve(self, system_url: str, public_id: str, context: Any) -> Any:  # noqa: ARG002
            if system_url == "wrap:" + _XML_NS:
                return self.resolve_string(_XML_NS_SCHEMA, context)
            if system_url.startswith("wrap:") and system_url[5:] in by_ns:
                namespace = system_url[5:]
                includes = "".join(
                    f'<xs:include schemaLocation="xsd:{name}"/>' for name in by_ns[namespace]
                )
                wrapper = (
                    f'<xs:schema xmlns:xs="{_XS}" targetNamespace="{namespace}">'
                    f"{includes}</xs:schema>"
                )
                return self.resolve_string(wrapper, context)
            if system_url.startswith("xsd:"):
                return self.resolve_string(etree.tostring(trees[system_url[4:]]), context)
            return None

    parser = etree.XMLParser(resolve_entities=False, no_network=True)
    parser.resolvers.add(_Resolver())
    imports = "".join(
        f'<xs:import namespace="{namespace}" schemaLocation="wrap:{namespace}"/>'
        for namespace in [*by_ns, _XML_NS]
    )
    return etree.fromstring(f'<xs:schema xmlns:xs="{_XS}">{imports}</xs:schema>'.encode(), parser)


@cache
def ews_schema() -> etree.XMLSchema:
    """The compiled EWS schema set (messages + types namespaces)."""
    return etree.XMLSchema(_compose(SCHEMA_DIR / "ews", SCHEMA_DIR / "ews-spec"))


@cache
def eas_schema() -> etree.XMLSchema:
    """The compiled ActiveSync schema set (one namespace per code page)."""
    return etree.XMLSchema(_compose(SCHEMA_DIR / "eas"))


# --------------------------------------------------------------------------- #
# Error rendering
# --------------------------------------------------------------------------- #

_EWS_NS_SHORT = {_EWS_TYPES: "t", _EWS_MESSAGES: "m", NS_SOAP: "soap"}
_BRACED_NS = re.compile(r"\{([^}]*)\}")
_PATH_SEGMENT = re.compile(r"/(?:[\w.-]+:)?([\w.-]+)(?:\[\d+\])?")


def _shorten(message: str) -> str:
    """``{ns}Name`` -> ``t:Name`` / ``AirSync:Name`` so messages are short and stable."""

    def short(match: re.Match[str]) -> str:
        namespace = match.group(1)
        return f"{_EWS_NS_SHORT.get(namespace, namespace)}:"

    return _BRACED_NS.sub(short, message)


def _clean_path(path: str | None, fallback: str) -> str:
    """``/m:A/m:B[2]/t:C`` -> ``A/B/C``."""
    segments = _PATH_SEGMENT.findall(path or "")
    return "/".join(segments) if segments else fallback


def _violations(
    schema: etree.XMLSchema, proto: str, context: str, root_name: str
) -> list[Violation]:
    return [
        Violation(proto, context, _clean_path(err.path, root_name), _shorten(err.message))
        for err in schema.error_log
    ]


# --------------------------------------------------------------------------- #
# EWS
# --------------------------------------------------------------------------- #


def _local(tag: Any) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else "?"


#: Operations this server implements whose response is not covered by any XSD in the schema set
#: (``tests/schemas/ews/`` holds the 55 files Microsoft's validation suite ships and
#: ``tests/schemas/ews-spec/`` the four protocol schemas it lacks, taken from the specifications:
#: availability, Out of Office, inbox rules, service configuration -- see
#: ``tests/schemas/README.md``). Their SOAP Body child cannot be validated; the SOAP header still
#: is. Each entry must be a registered operation and must really have no global element in the
#: compiled set (``tests/harness/test_schema_validation.py`` enforces both, so a schema refresh that
#: adds one forces its removal). Empty today: every operation the server registers has an XSD.
EWS_OPERATIONS_WITHOUT_SCHEMA: dict[str, str] = {}

_NO_GLOBAL_DECLARATION = "No matching global declaration available for the validation root"


def ews_without_schema(root_name: str) -> str | None:
    """Why ``root_name`` (a ``*Response`` element) is not validated against a schema of its own,
    or None.

    Either the operation is implemented but outside the schema set
    (:data:`EWS_OPERATIONS_WITHOUT_SCHEMA`), or it is not an operation of ours at all: an
    in-contract-but-unregistered operation draws a name-echoing typed ``ErrorInvalidRequest``
    (``ews/transport.py``), whose root is whatever the client called -- those are checked against
    a stand-in of the same shape (:func:`_validate_as_stand_in`).
    """
    if root_name in EWS_OPERATIONS_WITHOUT_SCHEMA:
        return EWS_OPERATIONS_WITHOUT_SCHEMA[root_name]
    if is_unregistered_answer(root_name):
        return "unregistered operation (typed ErrorInvalidRequest degradation)"
    return None


#: The stand-ins the typed error of an operation this server does not implement is validated as.
#: Such an answer carries none of the operation's payload (it is an error), and several of the
#: operations' own schemas make a payload member mandatory (``m:Reminders``, ``m:Persona``, ...),
#: so the schema of the real operation cannot be applied to it. What the schemas do fix is the
#: SHAPE: a batch answer (``m:<Op>Response`` > ``m:ResponseMessages`` > ``m:<Op>ResponseMessage``)
#: is DeleteItem's; a single-message answer (``ResponseClass`` on the root) is a bare
#: ``m:ResponseMessageType``, which DisableApp's answer is.
_BATCH_STAND_IN = "DeleteItem"
_SINGLE_STAND_IN = "DisableAppResponse"


def is_unregistered_answer(root_name: str) -> bool:
    """Whether ``root_name`` is the root of an unimplemented operation's typed error: a
    ``*Response`` (or GetPersona's ``*ResponseMessage``) of an operation the server lacks."""
    for suffix in ("ResponseMessage", "Response"):
        if root_name.endswith(suffix) and len(root_name) > len(suffix):
            return not _is_registered(root_name.removesuffix(suffix))
    return False


def _validate_as_stand_in(part: Any, name: str) -> list[Violation]:
    """Validate the typed error of an unimplemented operation against the shape it must have.

    ``part`` is the unknown root. The stand-in carries its content under a name the schema set
    knows, so every member -- ``MessageText`` before ``ResponseCode``, ``DescriptiveLinkKey``, the
    ``ResponseClass`` attribute, the absence of a ``ResponseMessages`` collection on a single
    message -- is checked exactly as for a real operation.
    """
    copy = etree.fromstring(etree.tostring(part))
    operation = name.removesuffix("ResponseMessage").removesuffix("Response")
    if copy.get("ResponseClass") is not None:
        copy.tag = f"{{{_EWS_MESSAGES}}}{_SINGLE_STAND_IN}"
    else:
        copy.tag = f"{{{_EWS_MESSAGES}}}{_BATCH_STAND_IN}Response"
        for node in copy.iter(f"{{{_EWS_MESSAGES}}}{operation}ResponseMessage"):
            node.tag = f"{{{_EWS_MESSAGES}}}{_BATCH_STAND_IN}ResponseMessage"
    if ews_schema().validate(copy):
        return []
    return _violations(ews_schema(), "EWS", name, name)


def _is_registered(operation: str) -> bool:
    """``GetUserAvailability`` is registered under its wire request name ``...Request``."""
    return operation in EWS_REGISTRY or f"{operation}Request" in EWS_REGISTRY


def _validate_ews(xml: bytes | str) -> tuple[list[Violation], list[str]]:
    """``(violations, root names that were skipped for want of a schema)``."""
    data = xml.encode("utf-8") if isinstance(xml, str) else xml
    try:
        envelope = etree.fromstring(data, _PARSER)
    except etree.XMLSyntaxError as exc:
        return [Violation("EWS", "-", "-", f"response is not well-formed XML: {exc}")], []
    if envelope.tag != f"{{{NS_SOAP}}}Envelope":
        return [Violation("EWS", _local(envelope.tag), "-", "response is not a SOAP Envelope")], []
    body = envelope.find(f"{{{NS_SOAP}}}Body")
    if body is None or len(body) == 0:
        return [Violation("EWS", "Envelope", "Body", "SOAP Body is missing or empty")], []
    header = envelope.find(f"{{{NS_SOAP}}}Header")
    found: list[Violation] = []
    skipped: list[str] = []
    schema = ews_schema()
    parts = [*(header if header is not None else []), *body]
    with _LOCK:
        for part in parts:
            if not isinstance(part.tag, str):  # a comment / processing instruction
                continue
            name = _local(part.tag)
            if part.tag == f"{{{NS_SOAP}}}Fault":
                found.append(Violation("EWS", name, name, "soap:Fault in a validated response"))
                continue
            if is_unregistered_answer(name):
                found.extend(_validate_as_stand_in(part, name))
                continue
            if schema.validate(part):
                continue
            errors = _violations(schema, "EWS", name, name)
            if (
                len(errors) == 1
                and _NO_GLOBAL_DECLARATION in errors[0].message
                and name in EWS_OPERATIONS_WITHOUT_SCHEMA
            ):
                skipped.append(name)
                continue
            found.extend(errors)
    return found, skipped


def validate_ews(xml: bytes | str) -> list[Violation]:
    """Validate one EWS SOAP response; ``[]`` means schema-valid.

    Like Microsoft's EWS adapter, the ``Header`` children and the ``Body`` children are
    validated separately against the composed schema set (``ServerVersionInfo`` is a global
    element of the types schema; each ``*Response`` is a global element of the messages schema).
    A body whose operation has no XSD in the set (:func:`ews_without_schema`) is not a violation.
    """
    return _validate_ews(xml)[0]


# --------------------------------------------------------------------------- #
# EAS
# --------------------------------------------------------------------------- #

#: Elements whose value is binary. The ActiveSync XSDs type these ``xs:string``
#: ([MS-ASDTYPE] "byte array"), so the XSD alone cannot say; Microsoft's own [MS-ASWBXML]
#: decoder special-cases exactly these two (``MS-ASWBXML.cs``: ``ConversationId`` /
#: ``ConversationIndex`` are read as base64 from OPAQUE). The XSD-derived ``xs:base64Binary``
#: elements (none in the EAS set at the pinned commit, but picked up automatically if an update
#: adds some) are added in :func:`binary_elements`.
_EAS_BINARY_BY_SPEC: dict[tuple[str, str], str] = {
    ("Email2", "ConversationId"): "[MS-ASEMAIL] 2.2.2.19 ConversationId (Bytes)",
    ("Email2", "ConversationIndex"): "[MS-ASEMAIL] 2.2.2.20 ConversationIndex (Bytes)",
}


@cache
def binary_elements() -> dict[tuple[str, str], str]:
    """``(namespace, tag)`` -> why it is binary: the spec list plus XSD ``xs:base64Binary``."""
    found = dict(_EAS_BINARY_BY_SPEC)
    for path in sorted((SCHEMA_DIR / "eas").glob("*.xsd")):
        root = etree.parse(str(path), _PARSER).getroot()
        namespace = root.get("targetNamespace", "")
        for element in root.iter(f"{_XSQ}element"):
            name, typ = element.get("name"), element.get("type")
            if name and typ and typ.rsplit(":", 1)[-1] == "base64Binary":
                found.setdefault((namespace, name), f"xs:base64Binary in {path.name}")
    return found


def eas_to_xml(root: Element) -> Any:
    """Our WBXML element tree -> lxml tree in Microsoft's namespace-per-code-page shape.

    ``OPAQUE`` data in a binary element becomes base64 text (what ``xs:base64Binary`` validates and
    what Microsoft's decoder produces for ConversationId/Index); ``OPAQUE`` anywhere else is read as
    text, as Microsoft's decoder does.
    """
    binary = binary_elements()

    def build(element: Element, parent: Any) -> Any:
        qname = f"{{{element.ns}}}{element.tag}"
        node = etree.Element(qname) if parent is None else etree.SubElement(parent, qname)
        text = element.text
        if element.data is not None:
            if (element.ns, element.tag) in binary:
                text = (text or "") + base64.b64encode(element.data).decode("ascii")
            else:
                text = (text or "") + element.data.decode("utf-8", "replace")
        if text is not None:
            node.text = text
        for child in element.children:
            build(child, node)
        return node

    return build(root, None)


#: command -> (namespace, tag) of the response root ([MS-ASCMD]); a mismatch is itself a violation.
EAS_RESPONSE_ROOTS: dict[str, tuple[str, str]] = {
    "Sync": ("AirSync", "Sync"),
    "FolderSync": ("FolderHierarchy", "FolderSync"),
    "FolderCreate": ("FolderHierarchy", "FolderCreate"),
    "FolderDelete": ("FolderHierarchy", "FolderDelete"),
    "FolderUpdate": ("FolderHierarchy", "FolderUpdate"),
    "GetItemEstimate": ("GetItemEstimate", "GetItemEstimate"),
    "ItemOperations": ("ItemOperations", "ItemOperations"),
    "MeetingResponse": ("MeetingResponse", "MeetingResponse"),
    "MoveItems": ("Move", "MoveItems"),
    "Ping": ("Ping", "Ping"),
    "Provision": ("Provision", "Provision"),
    "ResolveRecipients": ("ResolveRecipients", "ResolveRecipients"),
    "Search": ("Search", "Search"),
    "Settings": ("Settings", "Settings"),
    "SendMail": ("ComposeMail", "SendMail"),
    "SmartReply": ("ComposeMail", "SmartReply"),
    "SmartForward": ("ComposeMail", "SmartForward"),
    "ValidateCert": ("ValidateCert", "ValidateCert"),
}


def check_eas_opaque(root: Element, command: str = "-") -> list[Violation]:
    """Binary-valued elements must be WBXML ``OPAQUE``, not ``STR_I`` text.

    Apple's ActiveSync stack reads ``email2:ConversationId``/``ConversationIndex`` as OPAQUE
    bytes; an inline string made iOS Mail render nothing (2026-07-20). The XSDs call these
    ``xs:string`` so a schema validation cannot see it — this walk can.
    """
    binary = binary_elements()
    found: list[Violation] = []

    def walk(element: Element, path: str) -> None:
        here = f"{path}/{element.tag}" if path else element.tag
        why = binary.get((element.ns, element.tag))
        if why is not None and element.text and element.data is None:
            found.append(
                Violation(
                    "EAS",
                    command,
                    here,
                    f"{element.ns}:{element.tag} is binary ({why}) but was sent as inline text "
                    "(STR_I); it must be WBXML OPAQUE",
                )
            )
        for child in element.children:
            walk(child, here)

    walk(root, "")
    return found


def validate_eas(wbxml: bytes, command: str) -> list[Violation]:
    """Validate one EAS response body (WBXML) for ``command``; ``[]`` means valid.

    An empty body is valid (Microsoft's adapter skips validation for it: ``SendMail`` success, a
    ``Sync`` with nothing to say). Otherwise: decode, check the root matches the command, validate
    against the composed ActiveSync schema set, then run :func:`check_eas_opaque`.
    """
    if not wbxml:
        return []
    try:
        tree = decode(wbxml)
    except WbxmlError as exc:
        return [Violation("EAS", command, "-", f"response body is not decodable WBXML: {exc}")]
    found: list[Violation] = []
    expected = EAS_RESPONSE_ROOTS.get(command)
    if expected is not None and (tree.ns, tree.tag) != expected:
        found.append(
            Violation(
                "EAS",
                command,
                tree.tag,
                f"response root is {tree.ns}:{tree.tag}, expected {expected[0]}:{expected[1]}",
            )
        )
    xml = eas_to_xml(tree)
    schema = eas_schema()
    with _LOCK:
        if not schema.validate(xml):
            found.extend(_violations(schema, "EAS", command, tree.tag))
    found.extend(check_eas_opaque(tree, command))
    return found


# --------------------------------------------------------------------------- #
# Known violations
# --------------------------------------------------------------------------- #


def match_known(violation: Violation) -> KnownViolation | None:
    """The first ``known_violations.py`` entry covering ``violation``, if any."""
    for known in KNOWN_VIOLATIONS:
        if known.proto != violation.proto:
            continue
        if not re.fullmatch(known.context, violation.context):
            continue
        if not re.fullmatch(known.path, violation.path):
            continue
        if known.message and not re.search(known.message, violation.message):
            continue
        return known
    return None


# --------------------------------------------------------------------------- #
# The central hook
# --------------------------------------------------------------------------- #

_CHUNKS_KEY = "schema_validation_chunks"
_REPORT_ENV = "PYEXCHANGE_SCHEMA_REPORT"


@dataclass
class SchemaValidationHook:
    """Collects violations from the middleware; ``tests/conftest.py`` drains it per test.

    ``validated`` counts responses that were actually schema-checked, ``empty`` the EAS 200s with no
    body, ``skipped`` anything not checkable (non-200, a streaming response with no captured chunk),
    ``unschematized`` EWS bodies of operations that have no XSD (their header is still checked).
    """

    validated: Counter[str] = field(default_factory=Counter)
    empty: Counter[str] = field(default_factory=Counter)
    skipped: Counter[str] = field(default_factory=Counter)
    suppressed: Counter[int] = field(default_factory=Counter)
    unschematized: Counter[str] = field(default_factory=Counter)
    pending: list[Violation] = field(default_factory=list)
    enabled: bool = True

    # -- bookkeeping --------------------------------------------------------------------------

    def begin_test(self) -> None:
        self.pending.clear()

    def end_test(self) -> list[Violation]:
        """Violations recorded since :meth:`begin_test` that no known-violation entry covers."""
        found = list(self.pending)
        self.pending.clear()
        return found

    def record(self, violations: list[Violation]) -> None:
        report = os.environ.get(_REPORT_ENV)
        for violation in violations:
            known = match_known(violation)
            if report:
                with open(report, "a", encoding="utf-8") as handle:
                    handle.write(
                        json.dumps(
                            {
                                "proto": violation.proto,
                                "context": violation.context,
                                "path": violation.path,
                                "message": violation.message,
                                "known": known is not None,
                                "test": os.environ.get("PYTEST_CURRENT_TEST", ""),
                            }
                        )
                        + "\n"
                    )
            if known is not None:
                self.suppressed[KNOWN_VIOLATIONS.index(known)] += 1
            else:
                self.pending.append(violation)

    # -- the two protocols --------------------------------------------------------------------

    def check_eas(self, command: str, payload: bytes) -> None:
        if not payload:
            self.empty["EAS"] += 1
            return
        self.validated["EAS"] += 1
        self.record(validate_eas(payload, command))

    def check_ews(self, payload: bytes) -> None:
        found, skipped = _validate_ews(payload)
        self.validated["EWS"] += 1
        for name in skipped:
            self.unschematized[name] += 1
        self.record(found)

    # -- aiohttp middleware -------------------------------------------------------------------

    @web.middleware
    async def middleware(
        self,
        request: web.Request,
        handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    ) -> web.StreamResponse:
        response = await handler(request)
        if not self.enabled or request.method != "POST":
            return response
        path = request.path.lower()
        try:
            if path == EAS_PATH.lower():
                self._on_eas(request, response)
            elif path == EWS_PATH.lower():
                self._on_ews(response)
        except Exception as exc:  # noqa: BLE001 - a validator bug must show up as a violation
            self.pending.append(Violation("-", "-", "-", f"schema-validation hook failed: {exc!r}"))
        return response

    def _on_eas(self, request: web.Request, response: web.StreamResponse) -> None:
        if response.status != 200 or not isinstance(response, web.Response):
            self.skipped["EAS"] += 1
            return
        try:
            command = parse_query(request.rel_url.raw_query_string).command
        except EasQueryError:
            self.skipped["EAS"] += 1
            return
        body = response.body
        self.check_eas(command, bytes(body) if isinstance(body, bytes | bytearray) else b"")

    def _on_ews(self, response: web.StreamResponse) -> None:
        if response.status != 200:
            self.skipped["EWS"] += 1  # SOAP faults / plain-text 4xx are not schema-defined
        elif isinstance(response, web.Response):
            body = response.body
            self.check_ews(bytes(body) if isinstance(body, bytes | bytearray) else b"")
        else:  # GetStreamingEvents: every chunk is a complete envelope
            chunks = response.get(_CHUNKS_KEY, [])
            if not chunks:
                self.skipped["EWS"] += 1
            for chunk in chunks:
                self.check_ews(chunk)


#: The process-wide hook ``tests/conftest.py`` installs.
HOOK = SchemaValidationHook()


def capture_stream_chunks(
    original: Callable[..., Awaitable[None]],
) -> Callable[..., Awaitable[None]]:
    """Wrap ``StreamResponse.write`` to remember each chunk, so streamed envelopes are validated."""

    async def write(self: web.StreamResponse, data: bytes | bytearray | memoryview) -> None:
        self.setdefault(_CHUNKS_KEY, []).append(bytes(data))
        await original(self, data)

    return write
