"""Capture mode: record the traffic of designated TEST mailboxes for the replay corpus.

Real Apple traffic is recorded once per OS release and replayed against the server on every
commit. This module is the recording half. With
``PYEXCHANGE_CAPTURE_MAILBOXES=user-a@example.org,user-b@example.org`` every EAS / EWS /
Autodiscover request that was **authenticated as one of those mailboxes** is written, request and
response, as one JSON line to ``PYEXCHANGE_CAPTURE_DIR`` (default ``./captures``)::

    <dir>/<mailbox>.<YYYY-MM-DD UTC>.jsonl      files 0600, directory 0700

Unauthenticated requests, a 401, and every other mailbox are never recorded; with the setting empty
(the default) the only cost is one dictionary lookup per request. It is NOT for real mail.

Record (one line, keys in this order; ``eas`` / ``ews`` appear only for their protocol)::

    {"v":1, "ts":"2026-10-12T10:11:12.345+00:00", "mailbox":"user-a@example.org",
     "proto":"EAS"|"EWS"|"AUTOD", "method":"POST", "path":"/Microsoft-Server-ActiveSync",
     "query":"Cmd=Sync&...", "status":200, "duration_ms":37, "user_agent":"Apple-iPhone/2201",
     "eas":{"cmd":"Sync","device_id":"..","device_type":"iPhone","protocol_version":"16.1"},
     "ews":{"ops":["GetFolder"],"request_server_version":"Exchange2007_SP1","error_codes":[..]},
     "request_headers":{..}, "response_headers":{..}, "streamed":false,
     "request":<body>, "response":<body>}

``<body>`` for EAS: ``{"size":N, "wbxml_b64":"..", "xml":".."}`` -- the exact WBXML and its decoded
reading (namespace-per-code-page XML, ``xmlns:AirSync="AirSync"`` like Microsoft's schemas; OPAQUE
values are base64 with ``opaque="base64"``). A body that cannot be decoded records ``decode_error``
instead of ``xml`` and is never an exception. For EWS / Autodiscover: ``{"size":N, "text":".."}``
(UTF-8). A streamed response (GetStreamingEvents) is the concatenation of its chunks, written when
the stream ends. ``size`` is always the length on the wire; ``"truncated":true`` marks a body cut to
:data:`MAX_BODY_BYTES` (an oversized EAS body is not decoded).

Redaction. No request header is stored except :data:`REQUEST_HEADER_ALLOW` (so never
``Authorization``), nor any response header except :data:`RESPONSE_HEADER_ALLOW`. The text of every
password-bearing element -- EAS ``Password`` ([MS-ASCMD] 2.2.3.132: Settings > DevicePassword,
ItemOperations, Search) and the EWS ``Password`` / ``TokenValue`` / ``ClientPublishSecret`` /
``ClientToken`` elements -- is replaced by ``***`` *in the bytes too*: an EAS body that needed
scrubbing is re-encoded from the scrubbed tree (``"redacted":N`` marks it). If a body cannot be
scrubbed with certainty (undecodable or oversized EAS body of Settings / ItemOperations / Search;
EWS text with a secret element the scrubber could not match) it is withheld, never stored raw.

Writing never touches the client's response: the middleware only snapshots the exchange (a few
references), and one background thread does the decoding, redaction, JSON and file I/O. A backlog
beyond :data:`MAX_PENDING_RECORDS` records is dropped (with a WARNING), a file past
:data:`MAX_FILE_BYTES` drops further records (one WARNING per file), and any I/O error is logged and
swallowed.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import os
import re
import stat
import threading
import time
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

from aiohttp import web

from .config import Config
from .eas.wbxml import Element, decode, encode

capture_log = logging.getLogger("pyexchangeserver.capture")

RECORD_VERSION = 1
REDACTED = "***"

#: A body is stored at most this long (the original length stays in ``size``).
MAX_BODY_BYTES = 2 * 1024 * 1024
#: The decoded-XML text of one EAS body is cut here (a tag-dense body expands a lot).
MAX_XML_CHARS = 8 * 1024 * 1024
#: Once a file holds this much, further records for it are dropped.
MAX_FILE_BYTES = 256 * 1024 * 1024
#: Records waiting for the writer thread: more than this (or more than
#: :data:`MAX_PENDING_BYTES` of bodies) and a new one is dropped rather than queued.
MAX_PENDING_RECORDS = 128
MAX_PENDING_BYTES = 256 * 1024 * 1024
#: Longest header / identity value stored.
VALUE_LIMIT = 1024
#: Seconds between repeats of the same kind of WARNING (backlog full, write failing).
WARN_INTERVAL = 60.0

#: The only request headers recorded. Never ``Authorization`` (or Cookie, or anything else).
REQUEST_HEADER_ALLOW = (
    "User-Agent",
    "Content-Type",
    "MS-ASProtocolVersion",
    "X-MS-PolicyKey",
    "Accept-Encoding",
)
#: The only response headers recorded (what a client could key behaviour off).
RESPONSE_HEADER_ALLOW = (
    "Content-Type",
    "MS-Server-ActiveSync",
    "X-MS-RP",
    "MS-ASProtocolVersions",
    "MS-ASProtocolCommands",
)

#: EAS elements whose text is a secret, in any namespace: Settings:Password (inside
#: DevicePassword), ItemOperations:Password and Search:Password -- all three are literally
#: ``Password`` ([MS-ASCMD] 2.2.3.132.1-3). The policy settings ``DevicePasswordEnabled``,
#: ``MinDevicePasswordLength`` ... are configuration, not secrets, and are kept.
EAS_SECRET_TAGS = frozenset({"Password"})
#: EAS commands whose request can carry such an element; an undecodable request of one of these
#: is withheld because it cannot be scrubbed.
EAS_CREDENTIAL_COMMANDS = frozenset({"Settings", "ItemOperations", "Search"})
#: EWS / Autodiscover elements whose text is a secret (the schemas' only credential-like names).
XML_SECRET_NAMES = ("Password", "TokenValue", "ClientPublishSecret", "ClientToken")

# `<t:Password ...>text</t:Password>` -- not self-closing; the text is plain characters or CDATA.
_XML_SECRET_ELEMENT = re.compile(
    r"(<(?P<prefix>(?:[\w.-]+:)?)(?P<name>" + "|".join(XML_SECRET_NAMES) + r")(?:\s[^>]*)?(?<!/)>)"
    r"(?:[^<]++|<!\[CDATA\[(?:(?!\]\]>).)*+\]\]>)*+"
    r"(</(?P=prefix)(?P=name)\s*>)",
    re.DOTALL,
)
_XML_SECRET_OPEN = re.compile(
    r"<(?:[\w.-]+:)?(?:" + "|".join(XML_SECRET_NAMES) + r")(?:\s[^>]*)?(?<!/)>"
)
_ILLEGAL_XML = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff￾￿]")
_FILENAME_UNSAFE = re.compile(r"[^A-Za-z0-9@._+-]")


def _posix_modes() -> bool:
    """True where Unix permission bits exist (``os.fchmod`` is absent on Windows, where a file's
    privacy comes from the ACL of the directory it is in, not from a mode)."""
    return os.name == "posix" and hasattr(os, "fchmod")


def _open_flags() -> int:
    """``os.open`` flags for an append-only record file.

    ``O_NOFOLLOW`` / ``O_CLOEXEC`` exist only on POSIX; ``O_BINARY`` only on Windows, where
    ``os.open`` otherwise defaults to text mode and would turn every ``\\n`` into ``\\r\\n`` (and
    make a record's byte length differ from what the size cap counted).
    """
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT
    for name in ("O_NOFOLLOW", "O_CLOEXEC", "O_BINARY"):
        flags |= getattr(os, name, 0)
    return flags


@dataclass(slots=True)
class Exchange:
    """One request/response pair, snapshotted by the access-log middleware."""

    mailbox: str
    started_at: datetime
    duration_ms: int
    proto: str
    method: str
    path: str
    query: str
    status: int
    user_agent: str | None
    cmd: str | None
    device_id: str | None
    device_type: str | None
    ver: str | None
    ops: list[str]
    error_codes: list[str]
    request_headers: dict[str, str]
    response_headers: dict[str, str]
    request_body: bytes | None
    request_size: int
    response_body: bytes | None
    response_size: int
    streamed: bool = False


def pick_headers(headers: Any, allow: Iterable[str]) -> dict[str, str]:
    """The allow-listed headers of ``headers`` (a case-insensitive mapping), value-capped."""
    picked: dict[str, str] = {}
    for name in allow:
        value = headers.get(name)
        if value is not None:
            picked[name] = str(value)[:VALUE_LIMIT]
    return picked


# --------------------------------------------------------------------------- #
# Redaction + rendering (run on the writer thread)
# --------------------------------------------------------------------------- #


def scrub_eas(root: Element) -> int:
    """Blank every :data:`EAS_SECRET_TAGS` element of ``root``; returns how many were blanked."""
    scrubbed = 0
    stack = [root]
    while stack:
        element = stack.pop()
        if element.tag in EAS_SECRET_TAGS:
            if element.text or element.data or element.children:
                scrubbed += 1
            element.text, element.data, element.children = REDACTED, None, []
            continue
        stack.extend(element.children)
    return scrubbed


def scrub_xml_text(text: str) -> tuple[str, int, bool]:
    """``(text, replaced, certain)``: ``text`` with each secret element's content set to ``***``.

    ``certain`` is False when a secret element's opening tag survives that the scrubber could not
    pair with a closing tag (malformed input) -- the caller must then not store the text.
    """
    if not any(name in text for name in XML_SECRET_NAMES):
        return text, 0, True
    replaced = 0

    def blank(match: re.Match[str]) -> str:
        nonlocal replaced
        replaced += 1
        return f"{match.group(1)}{REDACTED}{match.group(match.lastindex or 0)}"

    scrubbed = _XML_SECRET_ELEMENT.sub(blank, text)
    return scrubbed, replaced, len(_XML_SECRET_OPEN.findall(scrubbed)) == replaced


def eas_to_xml(root: Element) -> tuple[str, bool]:
    """``(xml, truncated)``: a readable namespace-per-code-page rendering of a WBXML tree.

    Matches the shape of ``tests/support/schema_validation.eas_to_xml`` (namespace URI ==
    the code page's short name, as in Microsoft's XSDs). OPAQUE data becomes base64 text on an
    ``opaque="base64"`` element. Iterative, so a hostile nesting depth cannot exhaust the stack.
    """
    namespaces: set[str] = set()
    walk = [root]
    while walk:
        element = walk.pop()
        namespaces.add(element.ns)
        walk.extend(element.children)
    declarations = " ".join(f'xmlns:{ns}="{ns}"' for ns in sorted(namespaces))

    parts: list[str] = []
    length = 0
    stack: list[tuple[Element, int, bool]] = [(root, 0, False)]
    while stack:
        element, depth, closing = stack.pop()
        pad = "  " * min(depth, 64)
        name = f"{element.ns}:{element.tag}"
        if closing:
            line = f"{pad}</{name}>"
        else:
            attrs = f" {declarations}" if depth == 0 else ""
            content: str | None = None
            if element.text is not None:
                content = escape(_ILLEGAL_XML.sub("", element.text), {"\r": "&#13;"})
            if element.data is not None:
                attrs += ' opaque="base64"'
                content = (content or "") + base64.b64encode(element.data).decode("ascii")
            if element.children:
                line = f"{pad}<{name}{attrs}>{content or ''}"
                stack.append((element, depth, True))
                stack.extend((child, depth + 1, False) for child in reversed(element.children))
            elif content is None:
                line = f"{pad}<{name}{attrs}/>"
            else:
                line = f"{pad}<{name}{attrs}>{content}</{name}>"
        parts.append(line)
        length += len(line) + 1
        if length > MAX_XML_CHARS:
            return "\n".join(parts), True
    return "\n".join(parts), False


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def eas_body_record(body: bytes | None, size: int, *, credential_command: bool) -> dict[str, Any]:
    """The ``request`` / ``response`` object of an EAS body (see the module docstring)."""
    out: dict[str, Any] = {"size": size}
    if not body:
        return out
    truncated = size > len(body) or len(body) > MAX_BODY_BYTES
    if truncated:
        out["truncated"] = True
    stored = body[:MAX_BODY_BYTES]
    tree: Element | None = None
    if truncated:
        out["decode_error"] = "not decoded: the body exceeds the capture size cap"
    else:
        try:
            tree = decode(body)
        except Exception as exc:  # noqa: BLE001 - a body we cannot read is recorded, not raised
            out["decode_error"] = f"{type(exc).__name__}: {exc}"
    if tree is None:
        # Nothing was scrubbed, so a body that may hold a password is not stored.
        if credential_command:
            out["wbxml_withheld"] = "undecodable body of a credential-bearing command"
        else:
            out["wbxml_b64"] = _b64(stored)
        return out
    scrubbed = scrub_eas(tree)
    raw: bytes | None = body
    if scrubbed:
        out["redacted"] = scrubbed
        try:
            raw = encode(tree)  # the original bytes still carry the secret
        except Exception as exc:  # noqa: BLE001
            raw = None
            out["wbxml_withheld"] = f"re-encoding the redacted tree failed: {exc}"
    try:
        out["xml"], xml_truncated = eas_to_xml(tree)
        if xml_truncated:
            out["xml_truncated"] = True
    except Exception as exc:  # noqa: BLE001
        out["xml_error"] = f"{type(exc).__name__}: {exc}"
    if raw is not None:
        out["wbxml_b64"] = _b64(raw)
    return out


def text_body_record(body: bytes | None, size: int) -> dict[str, Any]:
    """The ``request`` / ``response`` object of an EWS / Autodiscover (UTF-8 text) body."""
    out: dict[str, Any] = {"size": size}
    if not body:
        return out
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        text = body.decode("utf-8", "replace")
        out["invalid_utf8"] = True
    text, replaced, certain = scrub_xml_text(text)
    if not certain:
        out["text_withheld"] = "a secret element could not be redacted"
        return out
    if replaced:
        out["redacted"] = replaced
    if size > len(body) or len(body) > MAX_BODY_BYTES:
        out["truncated"] = True
        text = text.encode("utf-8")[:MAX_BODY_BYTES].decode("utf-8", "ignore")
    out["text"] = text
    return out


def build_record(ex: Exchange) -> dict[str, Any]:
    """The JSON-serialisable record of one exchange."""
    record: dict[str, Any] = {
        "v": RECORD_VERSION,
        "ts": ex.started_at.isoformat(timespec="milliseconds"),
        "mailbox": ex.mailbox,
        "proto": ex.proto,
        "method": ex.method,
        "path": ex.path,
        "query": ex.query,
        "status": ex.status,
        "duration_ms": ex.duration_ms,
        "user_agent": ex.user_agent,
    }
    if ex.proto == "EAS":
        record["eas"] = {
            "cmd": ex.cmd,
            "device_id": ex.device_id,
            "device_type": ex.device_type,
            "protocol_version": ex.ver,
        }
    elif ex.proto == "EWS":
        record["ews"] = {
            "ops": ex.ops,
            "request_server_version": ex.ver,
            "error_codes": ex.error_codes,
        }
    record["request_headers"] = ex.request_headers
    record["response_headers"] = ex.response_headers
    record["streamed"] = ex.streamed
    if ex.proto == "EAS":
        credential = ex.cmd in EAS_CREDENTIAL_COMMANDS
        record["request"] = eas_body_record(
            ex.request_body, ex.request_size, credential_command=credential
        )
        record["response"] = eas_body_record(
            ex.response_body, ex.response_size, credential_command=False
        )
    else:
        record["request"] = text_body_record(ex.request_body, ex.request_size)
        record["response"] = text_body_record(ex.response_body, ex.response_size)
    return record


def encode_record(record: dict[str, Any]) -> bytes:
    """One JSONL line. A lone surrogate from a hostile header survives as a ``\\udcXX`` escape."""
    line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
    return line.encode("utf-8", "backslashreplace")


# --------------------------------------------------------------------------- #
# The recorder
# --------------------------------------------------------------------------- #


class TrafficCapture:
    """Decides which mailboxes are recorded and writes their exchanges off the event loop."""

    def __init__(
        self,
        mailboxes: Iterable[str],
        directory: Path,
        *,
        max_file_bytes: int = MAX_FILE_BYTES,
    ) -> None:
        self._mailboxes = frozenset(m.strip().lower() for m in mailboxes if m.strip())
        self._dir = Path(directory)
        self._max_file_bytes = max_file_bytes
        self._lock = threading.Lock()
        self._executor: ThreadPoolExecutor | None = None
        self._closed = False
        self._pending = 0
        self._pending_bytes = 0
        self._dir_ready = False
        self._capped: set[str] = set()
        self._last_warned: dict[str, float] = {}

    # -- selection ------------------------------------------------------------------------

    @property
    def mailboxes(self) -> frozenset[str]:
        return self._mailboxes

    @property
    def directory(self) -> Path:
        return self._dir

    def wants(self, user: str | None) -> bool:
        """True when ``user`` (the authenticated primary address) is a capture mailbox."""
        return user is not None and user.lower() in self._mailboxes

    # -- submission (event-loop thread) -----------------------------------------------------

    def submit(self, exchange: Exchange) -> None:
        """Hand ``exchange`` to the writer thread; never blocks, never raises into the caller."""
        cost = (len(exchange.request_body) if exchange.request_body else 0) + (
            len(exchange.response_body) if exchange.response_body else 0
        )
        with self._lock:
            if self._closed:
                return
            if (
                self._pending >= MAX_PENDING_RECORDS
                or self._pending_bytes + cost > MAX_PENDING_BYTES
            ):
                full = True
            else:
                full = False
                self._pending += 1
                self._pending_bytes += cost
                if self._executor is None:
                    self._executor = ThreadPoolExecutor(
                        max_workers=1, thread_name_prefix="traffic-capture"
                    )
                executor = self._executor
        if full:
            self._warn("backlog", "capture writer is backlogged; dropping a record")
            return
        try:
            executor.submit(self._write_exchange, exchange, cost)
        except RuntimeError:  # the executor was shut down between the check and the submit
            self._settle(cost)

    def flush(self) -> None:
        """Block until every record submitted so far has been written (tests, shutdown)."""
        with self._lock:
            executor = self._executor
        if executor is None:
            return
        # RuntimeError: already closed (close() waited for the queue to drain).
        with contextlib.suppress(RuntimeError):
            executor.submit(lambda: None).result()

    def close(self) -> None:
        """Stop accepting records and wait for the writer to finish the queued ones."""
        with self._lock:
            self._closed = True
            executor = self._executor
        if executor is not None:
            executor.shutdown(wait=True)

    # -- writer thread --------------------------------------------------------------------

    def _settle(self, cost: int) -> None:
        with self._lock:
            self._pending -= 1
            self._pending_bytes -= cost

    def _warn(self, kind: str, message: str, *args: object) -> None:
        now = time.monotonic()
        if now - self._last_warned.get(kind, -WARN_INTERVAL) >= WARN_INTERVAL:
            self._last_warned[kind] = now
            capture_log.warning(message, *args)

    def _write_exchange(self, exchange: Exchange, cost: int) -> None:
        try:
            line = encode_record(build_record(exchange))
            self._append(exchange.mailbox, exchange.started_at.strftime("%Y-%m-%d"), line)
        except Exception as exc:  # noqa: BLE001 - capture must never take the server down
            self._warn(
                "write",
                "traffic capture could not record a request: %s: %s",
                type(exc).__name__,
                exc,
            )
        finally:
            self._settle(cost)

    def _ensure_dir(self) -> None:
        if self._dir_ready:
            return
        existed = self._dir.exists()
        self._dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not existed and _posix_modes():
            os.chmod(self._dir, 0o700)  # mkdir's mode is masked by the umask
        self._dir_ready = True

    def _append(self, mailbox: str, day: str, line: bytes) -> None:
        try:
            self._ensure_dir()
            path = self._dir / f"{_FILENAME_UNSAFE.sub('_', mailbox.lower())}.{day}.jsonl"
            fd = os.open(path, _open_flags(), 0o600)
            try:
                info = os.fstat(fd)
                if info.st_size + len(line) > self._max_file_bytes:
                    if str(path) not in self._capped:
                        self._capped.add(str(path))
                        capture_log.warning(
                            "capture file %s reached its %d-byte cap; further records dropped",
                            path,
                            self._max_file_bytes,
                        )
                    return
                if _posix_modes() and stat.S_IMODE(info.st_mode) != 0o600:
                    os.fchmod(fd, 0o600)
                view = memoryview(line)
                while view:
                    view = view[os.write(fd, view) :]
            finally:
                os.close(fd)
        except OSError:
            self._dir_ready = False  # the directory may have vanished; recreate next time
            raise


CAPTURE_KEY: web.AppKey[TrafficCapture] = web.AppKey("traffic_capture", TrafficCapture)


def install_capture(app: web.Application, config: Config) -> TrafficCapture | None:
    """Attach a :class:`TrafficCapture` to ``app`` when ``config`` lists capture mailboxes.

    Returns it (or ``None`` when capture is off -- nothing is attached and the access-log
    middleware pays one failed dictionary lookup per request). The recorder is flushed and
    stopped when the app cleans up.
    """
    if not config.capture_mailboxes:
        return None
    capture = TrafficCapture(config.capture_mailboxes, config.capture_dir)
    try:
        capture._ensure_dir()  # noqa: SLF001 - fail loudly at startup, not on the first request
    except OSError as exc:
        capture_log.warning("capture directory %s is not usable yet: %s", config.capture_dir, exc)
    app[CAPTURE_KEY] = capture

    async def close_capture(_app: web.Application) -> None:
        await asyncio.to_thread(capture.close)

    app.on_cleanup.append(close_capture)
    capture_log.info(
        "traffic capture ON for %d mailbox(es), writing to %s",
        len(capture.mailboxes),
        config.capture_dir,
    )
    return capture


__all__ = [
    "CAPTURE_KEY",
    "Exchange",
    "TrafficCapture",
    "build_record",
    "install_capture",
    "pick_headers",
]
