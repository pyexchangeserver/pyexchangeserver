"""SOAP 1.1 plumbing for the EWS endpoint.

EWS is plain SOAP 1.1 over POST — no WS-Security, no attachments ([MS-OXWSCORE]
§2.1). Requests are parsed with defusedxml, bounded in elements, nesting and tag
length (:func:`parse_envelope`); responses are hand-built strings in the exact
three-namespace shape of the spec examples (envelope ``soap:``, operations
``m:``, data types ``t:``), mirroring the hand-built XML approach of
:mod:`pyexchangeserver.autodiscover.pox`.

Dispatch is on the local-name of the first child of ``soap:Body`` (body-name
dispatch — SOAPAction is present on the wire but redundant and less reliable). The request headers
we honor are
``t:RequestServerVersion`` (any version the client sends is accepted; the response always
advertises the fixed Exchange 2013 SP1 build below, and the version selects which calendar
time-zone elements an item carries), ``t:ExchangeImpersonation`` and ``t:TimeZoneContext``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from itertools import islice
from xml.etree.ElementTree import Element, TreeBuilder
from xml.sax.saxutils import escape

from defusedxml import ElementTree as SafeET

from .errormessages import message_text as default_message_text

NS_SOAP = "http://schemas.xmlsoap.org/soap/envelope/"
NS_M = "http://schemas.microsoft.com/exchange/services/2006/messages"
NS_T = "http://schemas.microsoft.com/exchange/services/2006/types"

#: Assumed when the client sends no RequestServerVersion header.
DEFAULT_REQUEST_VERSION = "Exchange2013_SP1"

#: Fixed server build echoed in every response header ([MS-OXWSCDATA] §2.2.3.10).
SERVER_VERSION_INFO = (
    '<t:ServerVersionInfo MajorVersion="15" MinorVersion="0" '
    'MajorBuildNumber="1497" MinorBuildNumber="0" Version="Exchange2013_SP1"/>'
)


#: What XML 1.0 cannot carry at all, escaped or not: the C0 controls but TAB / LF / CR, the two
#: non-characters U+FFFE / U+FFFF, and a lone surrogate (not encodable as UTF-8). Stored text is
#: not clean of them -- a mail Subject decoded from an RFC 2047 word, an invite's SUMMARY, a note, a
#: name typed on the web -- and one such character makes the whole response ill-formed (the Mac
#: then loses the folder hierarchy or the folder). The EAS encoder strips the same set
#: (``eas/wbxml.py``).
XML_ILLEGAL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def xml_clean(text: str) -> str:
    """``text`` without the characters XML 1.0 cannot carry (unchanged, and not copied, if none).

    Safe on a WHOLE serialized document, not only on a field: XML 1.0 admits none of these
    characters anywhere (character data, attribute values, names, even as a ``&#x1;`` reference),
    so a well-formed document never holds one and removing them can only turn an ill-formed
    document into a well-formed one. The search comes first so the usual text pays one scan and no
    copy."""
    return text if XML_ILLEGAL.search(text) is None else XML_ILLEGAL.sub("", text)


class SoapParseError(Exception):
    """The request body is not a usable SOAP envelope (maps to HTTP 400)."""


#: Most elements one request may hold (recorded Mac traffic: 51; a batch of 1,000 events: ~30,000).
MAX_REQUEST_ELEMENTS = 100_000

#: Deepest nesting a request may have (Mac traffic: 10; the deepest restriction answered: 260).
MAX_REQUEST_DEPTH = 300

#: Most attributes one request may hold in all (recorded Mac traffic: 53; 1,000 events: ~3,000).
MAX_REQUEST_ATTRIBUTES = 100_000

#: Bytes handed to the XML parser per call, which holds the GIL until it returns (see _parse_xml).
_PARSE_CHUNK_BYTES = 64 * 1024

#: Longest start tag (or comment) a request may hold; a tag is built whole (Mac traffic: 237 bytes).
_MAX_MARKUP_BYTES = 64 * 1024


class _BoundedTreeBuilder(TreeBuilder):
    """The ElementTree builder, refusing the element that passes :data:`MAX_REQUEST_ELEMENTS`,
    :data:`MAX_REQUEST_DEPTH` or :data:`MAX_REQUEST_ATTRIBUTES`: the parser stops there, the rest
    of the body is never read and the tree never grows past the bounds.

    A comment or a processing instruction counts as an element. No request holds one, and text
    broken up by them is joined again at each break, so a body of ``ab<!---->`` repeated costs time
    that grows with the square of its size (tens of seconds for 8 MiB)."""

    def __init__(self) -> None:
        super().__init__()
        self._elements = 0
        self._depth = 0
        self._attributes = 0

    def _count(self) -> None:
        self._elements += 1
        if self._elements > MAX_REQUEST_ELEMENTS:
            raise SoapParseError("too many elements")

    def start(self, tag: str, attrs: dict[str, str]) -> Element:
        self._count()
        self._depth += 1
        if self._depth > MAX_REQUEST_DEPTH:
            raise SoapParseError("elements nested too deeply")
        self._attributes += len(attrs)
        if self._attributes > MAX_REQUEST_ATTRIBUTES:
            raise SoapParseError("too many attributes")
        return super().start(tag, attrs)

    def end(self, tag: str) -> Element:
        self._depth -= 1
        return super().end(tag)

    def comment(self, text: str | None) -> Element:
        self._count()
        return super().comment(text)

    def pi(self, target: str, text: str | None = None) -> Element:
        self._count()
        return super().pi(target, text)


def _parse_xml(body: bytes) -> Element:
    """The root element of ``body``, parsed as defusedxml's ``fromstring`` parses (a DTD may be
    present, an entity declaration or an external reference is refused) under the bounds above.

    The parser gets the body in pieces of :data:`_PARSE_CHUNK_BYTES`. One call over a big body
    keeps the GIL until it returns (a 64 MiB attachment is a fifth of a second of scanning) and
    stalls the event loop from a worker thread as much as on the loop itself; between two pieces
    every other thread gets its turn."""
    parser = SafeET.XMLParser(
        target=_BoundedTreeBuilder(), forbid_dtd=False, forbid_entities=True, forbid_external=True
    )
    view = memoryview(body)
    for start in range(0, len(view), _PARSE_CHUNK_BYTES):
        end = min(start + _PARSE_CHUNK_BYTES, len(view))
        parser.feed(view[start:end])
        # What the parser has not consumed after a piece is a tag (or comment) whose end it has
        # not seen; text is handed over as it comes. A start tag of a million attributes is built
        # whole, at 25 times its size and with the GIL held, so a tag still open past the bound
        # is refused unfinished.
        if end - max(parser.parser.CurrentByteIndex, 0) > _MAX_MARKUP_BYTES:
            raise SoapParseError("markup too long")
    return parser.close()


#: How many ``soap:Body`` child names :attr:`RequestHeader.operations` keeps.
_MAX_BODY_OPERATIONS = 8

#: ConnectingSID child elements that name a mailbox by address, in preference
#: order ([MS-OXWSCDATA] §2.2.3.10 ExchangeImpersonation). SID is not resolvable
#: (we have no AD SIDs) and is ignored.
_IMPERSONATION_ADDRESS_ELEMENTS = ("PrimarySmtpAddress", "SmtpAddress", "PrincipalName")


@dataclass(frozen=True, slots=True)
class RequestHeader:
    """The SOAP header fields the server honors."""

    request_server_version: str = DEFAULT_REQUEST_VERSION
    #: The address named in an ``ExchangeImpersonation``/``ConnectingSID`` header,
    #: i.e. the mailbox the caller asks to act as; None when the header is absent.
    #: Authorization (is the caller allowed to impersonate it) happens later, in
    #: :func:`pyexchangeserver.ews.access.build_access_context`.
    impersonated_address: str | None = None
    #: Local names of the ``soap:Body`` children (at most :data:`_MAX_BODY_OPERATIONS`).
    #: Dispatch uses only the first; the full list is for the access log, so a client
    #: that sends several operations in one envelope is visible as such.
    operations: tuple[str, ...] = ()
    #: The ``t:TimeZoneDefinition`` inside a ``t:TimeZoneContext`` header ([MS-OXWSGTZ]
    #: §2.2.3.4), or None. Zone-less ``xs:dateTime`` values in the request are local to it;
    #: resolved by :mod:`pyexchangeserver.ews.timezones` (the parse stays dumb here).
    time_zone_context: Element | None = None


def local_name(tag: str) -> str:
    """The local part of an ElementTree ``{namespace}tag`` name."""
    return tag.rsplit("}", 1)[-1]


def first_child(element: Element, local: str) -> Element | None:
    """First direct child whose local-name is ``local`` (namespace-agnostic)."""
    return next((child for child in element if local_name(child.tag) == local), None)


def parse_envelope(body: bytes) -> tuple[RequestHeader, Element]:
    """Parse a SOAP request into (header fields, the operation element).

    The operation element is the first child of ``soap:Body``. Raises
    :class:`SoapParseError` for anything that is not a well-formed envelope
    carrying at least one body element, and for one with more than
    :data:`MAX_REQUEST_ELEMENTS` elements or :data:`MAX_REQUEST_ATTRIBUTES` attributes, nested
    deeper than :data:`MAX_REQUEST_DEPTH` or holding a start tag or comment of more than
    ``_MAX_MARKUP_BYTES``.

    The cost is bounded by those limits and the GIL is let go between the pieces the body is parsed
    in, so a request handler may call this from a worker thread while the event loop runs.
    """
    try:
        root = _parse_xml(body)
    except SoapParseError:
        raise
    except Exception as exc:  # noqa: BLE001 - any parse failure is a malformed request
        raise SoapParseError("malformed XML") from exc
    if local_name(root.tag) != "Envelope":
        raise SoapParseError("root element is not a SOAP Envelope")
    body_element = first_child(root, "Body")
    if body_element is None:
        raise SoapParseError("SOAP envelope has no Body")
    operation = next(iter(body_element), None)
    if operation is None:
        raise SoapParseError("SOAP Body is empty")

    version = DEFAULT_REQUEST_VERSION
    impersonated_address: str | None = None
    time_zone_context: Element | None = None
    header_element = first_child(root, "Header")
    if header_element is not None:
        for node in header_element.iter():
            if local_name(node.tag) == "RequestServerVersion":
                version = node.get("Version") or version
                break
        impersonated_address = _impersonated_address(header_element)
        time_zone_context = _time_zone_context(header_element)
    operations = tuple(
        local_name(child.tag) for child in islice(body_element, _MAX_BODY_OPERATIONS)
    )
    return (
        RequestHeader(
            request_server_version=version,
            impersonated_address=impersonated_address,
            operations=operations,
            time_zone_context=time_zone_context,
        ),
        operation,
    )


def _time_zone_context(header_element: Element) -> Element | None:
    """The ``t:TimeZoneDefinition`` of a ``t:TimeZoneContext`` header, or None.

    A client that omits the wrapper (``TimeZoneContext`` carrying the Id directly) is
    tolerated: the context element itself is returned then.
    """
    context = first_child(header_element, "TimeZoneContext")
    if context is None:
        return None
    definition = first_child(context, "TimeZoneDefinition")
    # Not ``or``: an Id-only definition has no children, and a childless Element is falsy.
    return definition if definition is not None else context


def _impersonated_address(header_element: Element) -> str | None:
    """The mailbox address in an ExchangeImpersonation/ConnectingSID header, or None."""
    impersonation = first_child(header_element, "ExchangeImpersonation")
    if impersonation is None:
        return None
    connecting_sid = first_child(impersonation, "ConnectingSID")
    if connecting_sid is None:
        return None
    for element in _IMPERSONATION_ADDRESS_ELEMENTS:
        child = first_child(connecting_sid, element)
        if child is not None and child.text and child.text.strip():
            return child.text.strip()
    return None


# --------------------------------------------------------------------------- #
# Response construction
# --------------------------------------------------------------------------- #

_XML_DECL = '<?xml version="1.0" encoding="utf-8"?>'
_ENVELOPE_OPEN = f'<soap:Envelope xmlns:soap="{NS_SOAP}" xmlns:m="{NS_M}" xmlns:t="{NS_T}">'


def build_response_envelope(body_xml: str) -> str:
    """Wrap an ``m:*Response`` fragment in the standard response envelope.

    The ``m:``/``t:`` prefixes are declared once on the envelope, so fragments
    use them without redeclaring.

    Every EWS answer is finished here (the buffered ones, the unsupported-operation answer and each
    chunk of a GetStreamingEvents stream), so this is where :func:`xml_clean` runs over the whole
    text: an operation that builds XML from a stored string without the serializers' per-field
    helpers (an invite's SUMMARY in a free/busy detail, a display name in ResolveNames, ...) still
    cannot hand the client a document it cannot parse.
    """
    return xml_clean(
        f"{_XML_DECL}"
        f"{_ENVELOPE_OPEN}"
        f"<soap:Header>{SERVER_VERSION_INFO}</soap:Header>"
        f"<soap:Body>{body_xml}</soap:Body>"
        "</soap:Envelope>"
    )


def build_request_envelope(
    body_xml: str,
    *,
    version: str = DEFAULT_REQUEST_VERSION,
    impersonate: str | None = None,
    header_xml: str = "",
) -> str:
    """Wrap an ``m:*`` request fragment in a client request envelope.

    ``impersonate`` adds an ExchangeImpersonation/ConnectingSID header naming a
    mailbox by primary SMTP address, so the request runs against that mailbox
    (subject to the caller's delegate grant). ``header_xml`` is appended to the SOAP
    header verbatim (for example a ``t:TimeZoneContext``).
    """
    header = f'<t:RequestServerVersion Version="{version}"/>'
    if impersonate is not None:
        header += (
            "<t:ExchangeImpersonation><t:ConnectingSID>"
            f"<t:PrimarySmtpAddress>{impersonate}</t:PrimarySmtpAddress>"
            "</t:ConnectingSID></t:ExchangeImpersonation>"
        )
    header += header_xml
    return (
        f"{_XML_DECL}"
        f"{_ENVELOPE_OPEN}"
        f"<soap:Header>{header}</soap:Header>"
        f"<soap:Body>{body_xml}</soap:Body>"
        "</soap:Envelope>"
    )


def build_fault(faultcode: str, faultstring: str) -> str:
    """A minimal SOAP 1.1 fault envelope (faultcode/faultstring unqualified).

    Real Exchange stamps t:ServerVersionInfo into the header of every response,
    including faults; the Interop proxy schema-validates it on every response
    (MS-OXWSCDATA R1339), so faults must carry it too. Uses the full envelope
    open (with the t: namespace) rather than a bare soap-only envelope.

    Both strings are plain text and are escaped here, once: a faultstring can quote what the
    client sent (the address of a refused impersonation), and a ``<`` or ``&`` in it must not
    make the answer ill-formed.
    """
    return xml_clean(
        f"{_XML_DECL}"
        f"{_ENVELOPE_OPEN}"
        f"<soap:Header>{SERVER_VERSION_INFO}</soap:Header>"
        "<soap:Body><soap:Fault>"
        f"<faultcode>{escape(faultcode)}</faultcode>"
        f"<faultstring>{escape(faultstring)}</faultstring>"
        "</soap:Fault></soap:Body>"
        "</soap:Envelope>"
    )


#: The member the schema makes mandatory in an error answer of the item / folder operations
#: (``ItemInfoResponseMessageType`` needs ``m:Items``, ``FolderInfoResponseMessageType`` needs
#: ``m:Folders``), for the answer to a request that names nothing.
_ERROR_PAYLOAD = {
    **dict.fromkeys(("GetItem", "MoveItem", "CopyItem", "CreateItem", "UpdateItem"), "<m:Items/>"),
    **dict.fromkeys(
        ("GetFolder", "CreateFolder", "UpdateFolder", "MoveFolder", "CopyFolder"), "<m:Folders/>"
    ),
}


def operation_response(name: str, messages: list[str]) -> str:
    """The ``m:<Name>Response`` wrapper around per-item response messages.

    A batch response holds at least one message ([MS-OXWSCDATA] ``ArrayOfResponseMessagesType``),
    one per item of the request. A request that names no item at all (an empty ``ItemIds`` /
    ``FolderIds``) draws none, and an empty ``m:ResponseMessages`` is not valid; Exchange rejects
    such a request on its schema, so the answer is the one error message that says so.
    """
    if not messages:
        messages = [
            response_message(name, "Error", "ErrorSchemaValidation", _ERROR_PAYLOAD.get(name, ""))
        ]
    return (
        f"<m:{name}Response>"
        f"<m:ResponseMessages>{''.join(messages)}</m:ResponseMessages>"
        f"</m:{name}Response>"
    )


def error_head(response_code: str, message_text: str | None = None) -> str:
    """The leading members of an error ``ResponseMessageType``, in schema order.

    ``MessageText, ResponseCode, DescriptiveLinkKey`` ([MS-OXWSCDATA] 2.2.4.65): Exchange sends
    all three on every Error and Warning answer, and EWS client libraries raise
    ``MessageText`` as the exception text. ``message_text`` overrides the standard wording of
    the code (:mod:`.errormessages`). The optional ``MessageXml`` is not produced.
    """
    text = default_message_text(response_code) if message_text is None else message_text
    return (
        f"<m:MessageText>{escape(text)}</m:MessageText>"
        f"<m:ResponseCode>{response_code}</m:ResponseCode>"
        "<m:DescriptiveLinkKey>0</m:DescriptiveLinkKey>"
    )


def response_head(response_class: str, response_code: str, message_text: str | None = None) -> str:
    """The ``ResponseCode`` (and, for an Error or Warning, ``MessageText`` and
    ``DescriptiveLinkKey`` around it) of a ``ResponseMessageType`` element."""
    if response_class == "Success":
        return f"<m:ResponseCode>{response_code}</m:ResponseCode>"
    return error_head(response_code, message_text)


def response_message(
    name: str,
    response_class: str,
    response_code: str,
    inner_xml: str = "",
    *,
    message_text: str | None = None,
) -> str:
    """One ``m:<Name>ResponseMessage`` — batch semantics are per input item.

    An Error or Warning carries the ``MessageText`` and ``DescriptiveLinkKey`` Exchange always
    sends with it (:func:`error_head`); ``inner_xml`` is the operation's own members, which follow.
    """
    return (
        f'<m:{name}ResponseMessage ResponseClass="{response_class}">'
        f"{response_head(response_class, response_code, message_text)}{inner_xml}"
        f"</m:{name}ResponseMessage>"
    )


#: The unregistered operations whose response element IS a ``ResponseMessageType`` -- the
#: ``ResponseClass`` attribute sits on ``m:<Op>Response`` itself and there is no
#: ``m:ResponseMessages`` collection -- so their typed ``ErrorInvalidRequest`` must not be the
#: batch shape. Derived from the vendored XSDs (a global ``*Response`` element whose type chain
#: reaches ``ResponseMessageType`` but not ``BaseResponseMessageType``);
#: ``tests/ews/test_ews_typed_error_schema.py`` recomputes it, so a schema refresh that changes the
#: set fails there. ``GetMailTips`` is not in the vendored set (Microsoft ships no XSD for it
#: with the validation suite) but its response is of this kind too.
SINGLE_MESSAGE_OPERATIONS: frozenset[str] = frozenset(
    {
        "DisableApp",
        "FindConversation",
        "FindPeople",
        "GetAppManifests",
        "GetAppMarketplaceUrl",
        "GetDiscoverySearchConfiguration",
        "GetHoldOnMailboxes",
        "GetMailTips",
        "GetNonIndexableItemDetails",
        "GetNonIndexableItemStatistics",
        "GetPasswordExpirationDate",
        "GetReminders",
        "GetSearchableMailboxes",
        "GetSharingFolder",
        "GetSharingMetadata",
        "GetUserPhoto",
        "GetUserRetentionPolicyTags",
        "InstallApp",
        "PerformInstantSearch",
        "PerformReminderAction",
        "RefreshSharingFolder",
        "SetHoldOnMailboxes",
        "SetUserPhoto",
        "UninstallApp",
    }
)


def typed_error_response(
    op_name: str,
    *,
    response_code: str = "ErrorInvalidRequest",
    message_text: str | None = None,
) -> str:
    """A name-echoing typed error for an operation this server does not implement.

    Used for the graceful-degradation path (an in-contract-but-unregistered op): the reply is a
    schema-valid answer rather than a bare SOAP fault, so a client stops retrying instead of
    looping on an unparseable one. Its shape is the one the operation's own schema gives the
    answer; ``MessageText`` comes BEFORE ``ResponseCode`` (the ``ResponseMessageType`` element
    sequence ``MessageText, ResponseCode, DescriptiveLinkKey, MessageXml``), which is why
    :func:`response_message` is not reused for the single-message shapes. Callers wrap the result
    with :func:`build_response_envelope`.

    * Most operations are batch: ``m:<Op>Response`` > ``m:ResponseMessages`` >
      ``m:<Op>ResponseMessage``, even for one item (the default below).
    * The operations in :data:`SINGLE_MESSAGE_OPERATIONS` answer with the message itself: the
      ``ResponseClass`` is on ``m:<Op>Response`` ([MS-OXWSPERS] 3.1.4.1.3.3 for FindPeople, and
      the same for FindConversation, GetReminders, GetSharingMetadata, ... -- 23 of them in the
      vendored schemas).
    * GetPersona is the third kind: its answer is ``m:GetPersonaResponseMessage`` as the Body
      child, there is no ``m:GetPersonaResponse`` ([MS-OXWSPERS] 3.1.4.2: the WSDL output part is
      ``tns:GetPersonaResponseMessage``). Its schema makes ``m:Persona`` mandatory in the success
      answer; an error carries none (the schema check treats an unimplemented operation's error as
      the bare message -- see ``tests/support/schema_validation.py``).
    """
    head = error_head(response_code, message_text)
    if op_name == "GetPersona":
        return (
            f'<m:GetPersonaResponseMessage ResponseClass="Error">{head}'
            "</m:GetPersonaResponseMessage>"
        )
    if op_name in SINGLE_MESSAGE_OPERATIONS:
        return f'<m:{op_name}Response ResponseClass="Error">{head}</m:{op_name}Response>'
    message = (
        f'<m:{op_name}ResponseMessage ResponseClass="Error">{head}</m:{op_name}ResponseMessage>'
    )
    return operation_response(op_name, [message])
