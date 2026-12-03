"""EAS request query-value codec ([MS-ASHTTP] 2.2.1.1.1).

The command and its parameters ride in the request URI query in one of two forms:

* **plain text** (``?Cmd=FolderSync&User=..&DeviceId=..&DeviceType=..``), used by
  older clients and still accepted; and
* **base64-encoded** (a packed byte struct, supported by 12.1/14.x/16.x), which
  is what modern iOS sends.

A server must accept both. This module parses either into an :class:`EasQuery`,
and can build the base64 form (used by our EAS test client).

Note: the Locale (2 bytes) and Policy key (4 bytes) integers are decoded
little-endian; this is unverified against a device capture but affects neither
command dispatch nor Phase-1 behaviour.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
from urllib.parse import parse_qsl, unquote

from .protocol import (
    COMMAND_NAMES,
    NAME_TO_PARAM,
    PARAM_NAMES,
    Command,
    ParamTag,
    int_to_version,
    version_to_int,
)


class EasQueryError(ValueError):
    """Malformed EAS query value."""


@dataclass(slots=True)
class EasQuery:
    command: str
    device_id: str
    device_type: str
    protocol_version: str | None = None
    policy_key: int | None = None
    locale: int = 0
    params: dict[str, str] = field(default_factory=dict)

    @property
    def collection_id(self) -> str | None:
        return self.params.get("CollectionId")

    @property
    def user(self) -> str | None:
        return self.params.get("User")


def _looks_like_plain(query_string: str) -> bool:
    return any(part.split("=", 1)[0].lower() == "cmd" for part in query_string.split("&"))


def parse_query(query_string: str) -> EasQuery:
    """Parse a plain or base64 EAS query value into an :class:`EasQuery`."""
    if not query_string:
        raise EasQueryError("empty query string")
    if _looks_like_plain(query_string):
        return _parse_plain(query_string)
    return _parse_base64(query_string)


def _parse_plain(query_string: str) -> EasQuery:
    pairs = dict(parse_qsl(query_string, keep_blank_values=True))
    lower = {k.lower(): (k, v) for k, v in pairs.items()}
    if "cmd" not in lower:
        raise EasQueryError("plain query missing Cmd")
    command = lower["cmd"][1]
    device_id = lower.get("deviceid", ("", ""))[1]
    device_type = lower.get("devicetype", ("", ""))[1]
    params = {k: v for k, v in pairs.items() if k.lower() not in ("cmd", "deviceid", "devicetype")}
    return EasQuery(command=command, device_id=device_id, device_type=device_type, params=params)


def _parse_base64(query_string: str) -> EasQuery:
    # Percent-decode (the base64 '+' and '/' are %-encoded in the URL) but do not
    # treat '+' as space, so unquote (not unquote_plus) is correct here.
    token = unquote(query_string)
    padded = token + "=" * (-len(token) % 4)
    try:
        data = base64.b64decode(padded)
    except ValueError as exc:  # binascii.Error is a ValueError subclass
        raise EasQueryError(f"invalid base64 query: {exc}") from exc

    view = memoryview(data)
    pos = 0

    def take(n: int) -> bytes:
        nonlocal pos
        if pos + n > len(view):
            raise EasQueryError("truncated base64 query")
        chunk = bytes(view[pos : pos + n])
        pos += n
        return chunk

    def take_text() -> str:
        """A length-prefixed ASCII string. Bytes outside ASCII make the query malformed (a 400
        for the client), not an exception for the server to trip over."""
        try:
            return take(take(1)[0]).decode("ascii")
        except UnicodeDecodeError as exc:
            raise EasQueryError("non-ASCII text in the base64 query") from exc

    version_byte = take(1)[0]
    command_code = take(1)[0]
    locale = int.from_bytes(take(2), "little")
    device_id = take_text()
    policy_key_len = take(1)[0]
    policy_key = int.from_bytes(take(4), "little") if policy_key_len == 4 else None
    device_type = take_text()

    params: dict[str, str] = {}
    while pos < len(view):
        tag = take(1)[0]
        value = take_text()
        try:
            params[PARAM_NAMES[ParamTag(tag)]] = value
        except ValueError:
            params[f"tag{tag}"] = value  # unknown tag: keep for diagnostics

    try:
        command = COMMAND_NAMES[Command(command_code)]
    except ValueError as exc:
        raise EasQueryError(f"unknown command code {command_code}") from exc

    return EasQuery(
        command=command,
        device_id=device_id,
        device_type=device_type,
        protocol_version=int_to_version(version_byte),
        policy_key=policy_key,
        locale=locale,
        params=params,
    )


def build_base64_query(query: EasQuery) -> str:
    """Build the base64 query value for an :class:`EasQuery` (test-client side)."""
    if query.protocol_version is None:
        raise EasQueryError("base64 query requires a protocol_version")
    try:
        command_code = int(next(c for c, n in COMMAND_NAMES.items() if n == query.command))
    except StopIteration as exc:
        raise EasQueryError(f"unknown command {query.command!r}") from exc

    out = bytearray()
    out.append(version_to_int(query.protocol_version))
    out.append(command_code)
    out += query.locale.to_bytes(2, "little")
    dev_id = query.device_id.encode("ascii")
    out.append(len(dev_id))
    out += dev_id
    if query.policy_key is not None:
        out.append(4)
        out += query.policy_key.to_bytes(4, "little")
    else:
        out.append(0)
    dev_type = query.device_type.encode("ascii")
    out.append(len(dev_type))
    out += dev_type
    for name, value in query.params.items():
        if name not in NAME_TO_PARAM:
            continue
        encoded = value.encode("ascii")
        out += bytes([int(NAME_TO_PARAM[name]), len(encoded)])
        out += encoded
    return base64.b64encode(bytes(out)).decode("ascii").rstrip("=")
