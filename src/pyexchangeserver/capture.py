"""``pyexchange-capture`` — a logging stub for the Phase-0 device experiment.

Serves the three Exchange HTTPS paths, records every request verbatim (method,
query, headers, body — with EAS WBXML bodies decoded to a readable tree), and
returns just enough to keep a real iPhone/Mac talking so we can observe what the
clients actually send during account setup and first sync. It stores nothing and
implements no protocol logic; it exists only to capture golden transcripts.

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

from aiohttp import web

from .config import DEFAULT_HTTP_MAX_BODY_BYTES, Config
from .eas.wbxml import Element, WbxmlError, decode

EAS_PATH = "/Microsoft-Server-ActiveSync"
EWS_PATH = "/EWS/Exchange.asmx"
AUTODISCOVER_PATHS = ("/autodiscover/autodiscover.xml", "/Autodiscover/Autodiscover.xml")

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
    if "wbxml" in content_type.lower() or (body[:1] == b"\x03"):
        try:
            return "WBXML decoded:\n" + _pretty(decode(body))
        except WbxmlError as exc:
            return f"(WBXML decode failed: {exc})\nhex: {body[:512].hex()}"
    try:
        return body.decode("utf-8")
    except UnicodeDecodeError:
        return f"(binary {len(body)} bytes)\nhex: {body[:512].hex()}"


class CaptureServer:
    def __init__(self, out_dir: Path) -> None:
        self.out_dir = out_dir
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self._seq = 0

    def _record(self, surface: str, request: web.Request, body: bytes) -> None:
        self._seq += 1
        stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
        path = self.out_dir / f"{self._seq:04d}-{stamp}-{surface}.txt"
        headers = "\n".join(f"{k}: {v}" for k, v in request.headers.items())
        path.write_text(
            f"{request.method} {request.path_qs}\n\n"
            f"# headers\n{headers}\n\n"
            f"# body ({len(body)} bytes)\n"
            f"{_render_body(request.headers.get('Content-Type', ''), body)}\n",
            encoding="utf-8",
        )
        print(f"[capture] {surface}: {request.method} {request.path_qs} -> {path.name}")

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
        print=None,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
