"""``pyexchange-capture`` — a logging stub for the Phase-0 device experiment.

Serves the three Exchange HTTPS paths and records the method, EAS command,
selected headers and decoded protocol bodies with credentials redacted. Returns
just enough to keep a real iPhone/Mac talking during account setup and first sync.
Use test accounts: transcripts can still contain mail and personal data.

Run behind TLS (Apple clients require HTTPS) with a dev cert::

    PYEXCHANGE_TLS_CERT=cert.pem PYEXCHANGE_TLS_KEY=key.pem \
        uv run pyexchange-capture

Transcripts land in ./captures/ by default (override with ``--out``).
"""

from __future__ import annotations

import argparse
import ssl
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from xml.etree.ElementTree import ParseError, tostring

from aiohttp import web
from defusedxml.common import DefusedXmlException

from .config import DEFAULT_HTTP_MAX_BODY_BYTES, Config
from .eas.protocol import NAME_TO_COMMAND
from .eas.query import EasQueryError, parse_query
from .eas.wbxml import Element, WbxmlError, decode
from .ews.soap import SoapParseError, _parse_xml
from .trafficcapture import (
    MAX_BODY_BYTES,
    REDACTED,
    REQUEST_HEADER_ALLOW,
    XML_SECRET_NAMES,
    pick_headers,
    scrub_eas,
)

EAS_PATH = "/Microsoft-Server-ActiveSync"
EWS_PATH = "/EWS/Exchange.asmx"
AUTODISCOVER_PATHS = ("/autodiscover/autodiscover.xml", "/Autodiscover/Autodiscover.xml")
_HEADERS = tuple(name for name in REQUEST_HEADER_ALLOW if name != "X-MS-PolicyKey")
_XML_SECRETS = {name.lower() for name in XML_SECRET_NAMES} | {
    "authorization",
    "binarysecuritytoken",
    "security",
    "token",
}

# Advertised so a client completes the OPTIONS handshake and proceeds to POST.
EAS_VERSIONS = "14.0,14.1,16.0,16.1"
EAS_COMMANDS = (
    "Sync,SendMail,SmartForward,SmartReply,GetItemEstimate,FolderSync,FolderCreate,"
    "FolderDelete,FolderUpdate,MoveItems,GetItemEstimate,Ping,ItemOperations,Provision,"
    "ResolveRecipients,Settings,Search"
)


def _pretty(el: Element, indent: int = 0) -> str:
    pad = "  " * indent
    head = f"{pad}{el.ns}:{el.tag}"
    if el.tag == "PolicyKey":
        return f"{head} = {REDACTED!r}"
    if el.data is not None:
        return f"{head} = <{len(el.data)} bytes opaque>"
    if el.text is not None:
        return f"{head} = {el.text!r}"
    if not el.children:
        return head
    lines = [head, *(_pretty(c, indent + 1) for c in el.children)]
    return "\n".join(lines)


def _render_body(content_type: str, body: bytes) -> str:
    if not body:
        return "(empty body)"
    if len(body) > MAX_BODY_BYTES:
        return "(body exceeds capture limit)"
    if "wbxml" in content_type.lower() or (body[:1] == b"\x03"):
        try:
            tree = decode(body)
        except WbxmlError:
            return "(WBXML decode failed, body withheld)"
        scrub_eas(tree)
        return "WBXML decoded:\n" + _pretty(tree)

    # Parse before rendering so a malformed request, a second encoding or a nested
    # credential cannot make the original text or a hex dump reach the transcript.
    try:
        root = _parse_xml(body)
    except (ParseError, SoapParseError, DefusedXmlException, LookupError, ValueError):
        return "(XML decode failed, body withheld)"
    for node in root.iter():
        if node.tag.rpartition("}")[2].lower() in _XML_SECRETS:
            node.clear()
            node.text = REDACTED
        for name in node.attrib:
            if name.rpartition("}")[2].lower() in _XML_SECRETS:
                node.set(name, REDACTED)
    return tostring(root, encoding="unicode").replace(" />", "/>")


def _target(surface: str, request: web.Request) -> str:
    if surface == "other":
        return "(unknown path)"
    if surface == "eas" and request.query_string:
        try:
            command = parse_query(request.rel_url.raw_query_string).command
        except EasQueryError:
            return request.path
        if command in NAME_TO_COMMAND:
            return f"{request.path}?Cmd={command}"
    return request.path


class CaptureServer:
    def __init__(self, out_dir: Path) -> None:
        self.out_dir = out_dir
        self.out_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._seq = 0

    def _record(self, surface: str, request: web.Request, body: bytes) -> None:
        self._seq += 1
        stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
        target = _target(surface, request)
        selected = pick_headers(request.headers, _HEADERS)
        headers = "\n".join(f"{k}: {v}" for k, v in selected.items())
        rendered = "(body withheld)"
        if surface != "other":
            rendered = _render_body(request.content_type, body)
        # Exclusive creation with mode 0600 also keeps a restart or symlink from
        # overwriting an existing transcript.
        with NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            errors="backslashreplace",
            dir=self.out_dir,
            prefix=f"{self._seq:04d}-{stamp}-",
            suffix=f"-{surface}.txt",
            delete=False,
        ) as output:
            output.write(
                f"{request.method} {target}\n\n"
                f"# headers\n{headers}\n\n"
                f"# body ({len(body)} bytes)\n{rendered}\n"
            )
        print(f"[capture] {surface}: {request.method} {target} -> {Path(output.name).name}")

    async def eas(self, request: web.Request) -> web.Response:
        body = await request.read()
        self._record("eas", request, body)
        if request.method == "OPTIONS":
            return web.Response(
                headers={
                    "MS-Server-ActiveSync": "15.0",
                    "MS-ASProtocolVersions": EAS_VERSIONS,
                    "MS-ASProtocolCommands": EAS_COMMANDS,
                    "Public": "OPTIONS,POST",
                    "Allow": "OPTIONS,POST",
                }
            )
        return web.Response(body=b"")

    async def autodiscover(self, request: web.Request) -> web.Response:
        self._record("autodiscover", request, await request.read())
        return web.Response(content_type="text/xml", body=b"")

    async def ews(self, request: web.Request) -> web.Response:
        self._record("ews", request, await request.read())
        return web.Response(content_type="text/xml", body=b"")

    async def other(self, request: web.Request) -> web.Response:
        self._record("other", request, await request.read())
        return web.Response(status=404)


def build_app(out_dir: Path, max_body_bytes: int = DEFAULT_HTTP_MAX_BODY_BYTES) -> web.Application:
    server = CaptureServer(out_dir)
    # Same cap as the served app, so a >1 MiB client upload is recorded, not 413'd.
    app = web.Application(client_max_size=max_body_bytes)
    app.router.add_route("*", EAS_PATH, server.eas)
    for path in AUTODISCOVER_PATHS:
        app.router.add_route("*", path, server.autodiscover)
    app.router.add_route("*", EWS_PATH, server.ews)
    app.router.add_route("*", "/{tail:.*}", server.other)
    return app


def _ssl_context(config: Config) -> ssl.SSLContext | None:
    if config.tls_cert and config.tls_key:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(config.tls_cert, config.tls_key)
        return ctx
    return None


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pyexchange-capture", description=__doc__)
    parser.add_argument("--out", type=Path, default=Path("captures"), help="transcript directory")
    args = parser.parse_args(argv)

    config = Config.from_env()
    ssl_ctx = _ssl_context(config)
    scheme = "https" if ssl_ctx else "http"
    if ssl_ctx is None:
        print("WARNING: no TLS cert configured; Apple clients require HTTPS.")
        print("  set PYEXCHANGE_TLS_CERT and PYEXCHANGE_TLS_KEY (e.g. from mkcert).")
    # One line per bound host: joining them into a single URL would print a
    # malformed endpoint (e.g. "https://172.17.0.1,::") once http_host names
    # more than one address, which it may now do (see Config.http_host).
    endpoints = [f"{scheme}://{host}:{config.http_port}" for host in config.http_host]
    print(f"capture stub on {', '.join(endpoints)}, writing transcripts to {args.out}/")
    web.run_app(
        build_app(args.out, config.http_max_body_bytes),
        host=config.http_host,
        port=config.http_port,
        ssl_context=ssl_ctx,
        access_log=None,  # aiohttp's request line includes the raw query
        print=None,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
