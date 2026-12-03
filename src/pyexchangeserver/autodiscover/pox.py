"""POX Autodiscover endpoint ([MS-OXDSCLI] + [MS-ASCMD] 2.2.1.1).

One authenticated POST handler at ``/autodiscover/autodiscover.xml`` (path is
case-insensitive per [MS-OXDISCO] 2.2.3) dispatching on the request's
``AcceptableResponseSchema``:

- **mobilesync** ([MS-ASCMD] 4.2.4) — advertises the EAS endpoint
  (``Type=MobileSync``); what iOS asks for.
- **outlook/2006a** ([MS-OXDSCLI] 4.3) — an ``EXPR`` Protocol block carrying
  ``EwsUrl``/``ASUrl``/``OOFUrl`` + ``AuthPackage=basic``; what macOS system
  apps and Outlook for Mac consume.
- anything else — framework error 601 (no provider for the requested schema).

Responses are hand-built XML in the exact default-namespace shape of the spec
examples (Apple's parser is particular about namespace layout). The public host
for advertised URLs comes from ``PYEXCHANGE_EXTERNAL_HOST`` or, when unset, the
request's ``Host`` header — correct both on the LAN and behind a proxy.
"""

from __future__ import annotations

import asyncio
import uuid
from xml.sax.saxutils import escape

from aiohttp import web
from defusedxml import ElementTree as SafeET
from sqlalchemy.orm import Session, sessionmaker

from ..accesslog import access_record, install_access_log, request_body_errors
from ..eas.auth import AuthCache, AuthError, authenticate, parse_basic_auth
from ..httpguard import HttpAuthGuard
from ..store import session_scope

SCHEMA_MOBILESYNC = (
    "http://schemas.microsoft.com/exchange/autodiscover/mobilesync/responseschema/2006"
)
SCHEMA_OUTLOOK = "http://schemas.microsoft.com/exchange/autodiscover/outlook/responseschema/2006a"
NS_OUTER = "http://schemas.microsoft.com/exchange/autodiscover/responseschema/2006"

EAS_PATH = "/Microsoft-Server-ActiveSync"
EWS_PATH = "/EWS/Exchange.asmx"

#: A POX request is a few hundred bytes of XML. The read is bounded far below the
#: app-wide request cap (which this endpoint shares with EAS/EWS and sizes for
#: attachments); anything larger draws 413.
MAX_REQUEST_BYTES = 64 * 1024


async def _read_bounded(request: web.Request, limit: int) -> bytes:
    """The request body, reading at most ``limit`` bytes; 413 if it is larger.

    Rejects on a declared Content-Length up front, and otherwise reads in chunks
    and stops at the bound, so a chunked or lying sender cannot make us buffer
    more than ``limit`` plus one chunk.
    """
    declared = request.content_length
    if declared is not None and declared > limit:
        raise web.HTTPRequestEntityTooLarge(max_size=limit, actual_size=declared)
    chunks: list[bytes] = []
    total = 0
    with request_body_errors():  # a client that hangs up mid-body is a 499, not a 500
        async for chunk in request.content.iter_chunked(8192):
            total += len(chunk)
            if total > limit:
                raise web.HTTPRequestEntityTooLarge(max_size=limit, actual_size=total)
            chunks.append(chunk)
    return b"".join(chunks)


def parse_autodiscover_request(body: bytes) -> tuple[str | None, str | None, int]:
    """Extract (EMailAddress, AcceptableResponseSchema, Request count) from a POX request.

    Namespace-agnostic (the two request flavors differ only in xmlns); returns
    ``(None, None, 0)`` for malformed XML rather than raising. The Request count
    matters because more than one Request element is the 600 error ([MS-ASCMD]
    R3799), distinct from a malformed body.
    """
    try:
        root = SafeET.fromstring(body)
    except Exception:  # noqa: BLE001 - any parse failure is "invalid request"
        return None, None, 0
    email: str | None = None
    schema: str | None = None
    requests = 0
    for node in root.iter():
        tag = node.tag.rsplit("}", 1)[-1]
        if tag == "Request":
            requests += 1
        elif tag == "EMailAddress" and node.text:
            email = node.text.strip()
        elif tag == "AcceptableResponseSchema" and node.text:
            schema = node.text.strip()
    return email, schema, requests


def build_mobilesync_response(display_name: str, email: str, eas_url: str) -> str:
    """The MobileSync settings response ([MS-ASCMD] 4.2.4)."""
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        f'<Autodiscover xmlns="{NS_OUTER}">\n'
        f'  <Response xmlns="{SCHEMA_MOBILESYNC}">\n'
        "    <Culture>en:us</Culture>\n"
        "    <User>\n"
        f"      <DisplayName>{escape(display_name)}</DisplayName>\n"
        f"      <EMailAddress>{escape(email)}</EMailAddress>\n"
        "    </User>\n"
        "    <Action>\n"
        "      <Settings>\n"
        "        <Server>\n"
        "          <Type>MobileSync</Type>\n"
        f"          <Url>{escape(eas_url)}</Url>\n"
        f"          <Name>{escape(eas_url)}</Name>\n"
        "        </Server>\n"
        "      </Settings>\n"
        "    </Action>\n"
        "  </Response>\n"
        "</Autodiscover>\n"
    )


def build_mobilesync_error_response(requested_email: str, status: int, message: str) -> str:
    """The MobileSync Action>Error response ([MS-ASCMD] 4.2.6, R3818).

    Status 2 (protocol error) is the only non-success code the spec defines;
    success (1) is never sent because Error only appears on failure (R4001).
    The User block echoes the address the client asked about.
    """
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        f'<Autodiscover xmlns="{NS_OUTER}">\n'
        f'  <Response xmlns="{SCHEMA_MOBILESYNC}">\n'
        "    <Culture>en:us</Culture>\n"
        "    <User>\n"
        f"      <EMailAddress>{escape(requested_email)}</EMailAddress>\n"
        "    </User>\n"
        "    <Action>\n"
        "      <Error>\n"
        f"        <Status>{status}</Status>\n"
        f"        <Message>{escape(message)}</Message>\n"
        "        <DebugData>MailUser</DebugData>\n"
        "      </Error>\n"
        "    </Action>\n"
        "  </Response>\n"
        "</Autodiscover>\n"
    )


def _legacy_dn(email: str) -> str:
    local = email.split("@", 1)[0]
    return (
        "/o=First Organization/ou=Exchange Administrative Group (FYDIBOHF23SPDLT)"
        f"/cn=Recipients/cn={local}"
    )


def _deployment_id(email: str) -> str:
    domain = email.rsplit("@", 1)[-1].lower()
    return str(uuid.uuid5(uuid.NAMESPACE_DNS, domain))


def build_outlook_response(display_name: str, email: str, host: str) -> str:
    """The outlook/2006a settings response with an EXPR block ([MS-OXDSCLI] 4.3)."""
    ews_url = f"https://{host}{EWS_PATH}"
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        f'<Autodiscover xmlns="{NS_OUTER}">\n'
        f'  <Response xmlns="{SCHEMA_OUTLOOK}">\n'
        "    <User>\n"
        f"      <DisplayName>{escape(display_name)}</DisplayName>\n"
        f"      <LegacyDN>{escape(_legacy_dn(email))}</LegacyDN>\n"
        f"      <AutoDiscoverSMTPAddress>{escape(email)}</AutoDiscoverSMTPAddress>\n"
        f"      <DeploymentId>{_deployment_id(email)}</DeploymentId>\n"
        "    </User>\n"
        "    <Account>\n"
        "      <AccountType>email</AccountType>\n"
        "      <Action>settings</Action>\n"
        "      <MicrosoftOnline>False</MicrosoftOnline>\n"
        "      <ConsumerMailbox>False</ConsumerMailbox>\n"
        "      <Protocol>\n"
        "        <Type>EXPR</Type>\n"
        f"        <Server>{escape(host)}</Server>\n"
        "        <SSL>on</SSL>\n"
        "        <AuthPackage>basic</AuthPackage>\n"
        f"        <EwsUrl>{escape(ews_url)}</EwsUrl>\n"
        f"        <ASUrl>{escape(ews_url)}</ASUrl>\n"
        f"        <OOFUrl>{escape(ews_url)}</OOFUrl>\n"
        f"        <CertPrincipalName>msstd:{escape(host)}</CertPrincipalName>\n"
        "      </Protocol>\n"
        "    </Account>\n"
        "  </Response>\n"
        "</Autodiscover>\n"
    )


def build_error_response(code: int, message: str) -> str:
    """A framework error ([MS-OXDSCLI] 4.5): 600 invalid request, 601 no provider."""
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        f'<Autodiscover xmlns="{NS_OUTER}">\n'
        "  <Response>\n"
        '    <Error Time="00:00:00.0000000" Id="0">\n'
        f"      <ErrorCode>{code}</ErrorCode>\n"
        f"      <Message>{escape(message)}</Message>\n"
        "      <DebugData/>\n"
        "    </Error>\n"
        "  </Response>\n"
        "</Autodiscover>\n"
    )


def _sign_in(
    factory: sessionmaker[Session], cache: AuthCache, auth_header: str | None
) -> tuple[str, str, set[str]]:
    """Authenticate the request: (display name, primary address, every address of the user).

    The addresses are casefolded. Raises :class:`AuthError` when the credentials are refused. The
    whole database block is one function because it runs in a worker thread: the password check
    (argon2, about 0.1 s) must not hold the event loop, and the aliases are loaded lazily, on the
    session that signed the user in.
    """
    with session_scope(factory) as session:
        user = authenticate(session, parse_basic_auth(auth_header), cache)
        display_name, address = user.display_name, user.primary_address
        own_addresses = {address.casefold()} | {
            alias.address.casefold() for alias in user.addresses
        }
        return display_name, address, own_addresses


def add_autodiscover_routes(
    app: web.Application,
    factory: sessionmaker[Session],
    *,
    auth_cache: AuthCache | None = None,
    external_host: str | None = None,
    guard: HttpAuthGuard | None = None,
) -> None:
    """Register the case-insensitive POX Autodiscover POST route on ``app``.

    ``guard`` applies the shared per-client-IP auth-failure limiter behind the
    trusted reverse proxy (``httpguard``); ``None`` is the inert guard, i.e. no
    limiting.
    """
    cache = auth_cache or AuthCache()
    auth_guard = guard if guard is not None else HttpAuthGuard()
    install_access_log(app)

    def _xml(text: str, *, status: int = 200) -> web.Response:
        return web.Response(text=text, status=status, content_type="text/xml", charset="utf-8")

    def _json(payload: dict, *, status: int = 200) -> web.Response:
        return web.json_response(payload, status=status)

    async def handle(request: web.Request) -> web.Response:
        # Authenticate first, then read (bounded): an unauthenticated client must
        # not be able to make the server buffer a body. The checks of one client address run
        # one at a time, so each sees the block the one before it caused.
        record = access_record(request)
        auth_header = request.headers.get("Authorization")
        try:
            async with auth_guard.turn(request, auth_header, cache):
                with auth_guard.attempt(request, record, auth_header):
                    display_name, address, own_addresses = await asyncio.to_thread(
                        _sign_in, factory, cache, auth_header
                    )
        except AuthError:
            return web.Response(
                status=401, headers={"WWW-Authenticate": 'Basic realm="pyexchangeserver"'}
            )
        record.user = address

        body = await _read_bounded(request, MAX_REQUEST_BYTES)
        record.request_body = body
        requested_email, schema, request_count = parse_autodiscover_request(body)
        if request_count > 1:
            # More than one Request element is the 600 error ([MS-ASCMD] R3799).
            return _xml(build_error_response(600, "Invalid request"))
        host = external_host or request.host
        if schema == SCHEMA_MOBILESYNC:
            if requested_email is not None and requested_email.casefold() not in own_addresses:
                # The framework hosting the provider failed to locate the asked-for
                # mailbox: Response > Action > Error, Status never 1 ([MS-ASCMD]
                # R3818/R4001, S01_TC02).
                return _xml(
                    build_mobilesync_error_response(
                        requested_email, 2, "The e-mail address cannot be found."
                    )
                )
            eas_url = f"https://{host}{EAS_PATH}"
            return _xml(build_mobilesync_response(display_name, address, eas_url))
        if schema == SCHEMA_OUTLOOK:
            return _xml(build_outlook_response(display_name, address, host))
        if schema is None:
            return _xml(build_error_response(600, "Invalid request"))
        return _xml(build_error_response(601, "Requested schema is not supported"))

    async def handle_v2(request: web.Request) -> web.Response:
        """Autodiscover v2 JSON GET ([MS-OXDISCO] 2.2.4): ``?Email=&Protocol=``.

        Anonymous by design (no auth requirement, mirroring the real service's
        unauthenticated locate step) — deliberately does not call ``authenticate``.
        """
        protocol = request.query.get("Protocol")
        _ = request.query.get("Email")  # optional; accepted but not used to gate
        if not protocol:
            return _json(
                {"ErrorCode": "MissingProtocol", "Message": "Protocol is required"}, status=400
            )
        host = external_host or request.host
        protocol_urls = {
            "ews": f"https://{host}{EWS_PATH}",
            "activesync": f"https://{host}{EAS_PATH}",
            "autodiscoverv1": f"https://{host}/Autodiscover/Autodiscover.xml",
        }
        url = protocol_urls.get(protocol.casefold())
        if url is None:
            return _json(
                {"ErrorCode": "UnknownProtocol", "Message": f"Unsupported protocol: {protocol}"},
                status=400,
            )
        return _json({"Protocol": protocol, "Url": url})

    # [MS-OXDISCO] 2.2.3: the URI is not case-sensitive.
    app.router.add_post(r"/{a:(?i:autodiscover)}/{b:(?i:autodiscover\.xml)}", handle)
    app.router.add_get(r"/{a:(?i:autodiscover)}/{b:(?i:autodiscover\.json)}", handle_v2)
