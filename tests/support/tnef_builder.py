"""Build small synthetic TNEF ([MS-OXTNEF]) streams for the winmail.dat tests.

Nothing here is a captured sample: every stream is assembled from the wire layout in the spec, so
the fixtures carry no third-party content. Only what the decoder reads is modelled -- attachments
(legacy attributes and the MAPI attachment block), the message body properties, and the OEM code
page.

Layout: a 6-byte header (signature, key), then attributes ``level(1) id(2) type(2) length(4) data
checksum(2)``. MAPI property blocks are ``count(4)`` + properties ``type(2) id(2) value``; variable
length values are ``count(4) length(4) data`` padded to 4 bytes.
"""

from __future__ import annotations

import struct

SIGNATURE = 0x223E9F78

LVL_MESSAGE, LVL_ATTACHMENT = 1, 2

PT_SHORT, PT_LONG, PT_BOOLEAN = 0x02, 0x03, 0x0B
PT_STRING8, PT_UNICODE, PT_BINARY, PT_OBJECT = 0x1E, 0x1F, 0x102, 0x0D

PR_BODY, PR_RTF_COMPRESSED, PR_BODY_HTML = 0x1000, 0x1009, 0x1013
PR_INTERNET_CPID = 0x3FDE
PR_DISPLAY_NAME = 0x3001
PR_ATTACH_DATA, PR_ATTACH_FILENAME, PR_ATTACH_METHOD = 0x3701, 0x3704, 0x3705
PR_ATTACH_LONG_FILENAME, PR_ATTACH_MIME_TAG = 0x3707, 0x370E

ATT_BODY, ATT_ATTACH_DATA, ATT_ATTACH_TITLE = 0x800C, 0x800F, 0x8010
ATT_ATTACH_RENDDATA, ATT_MAPI_PROPS, ATT_ATTACHMENT = 0x9002, 0x9003, 0x9005
ATT_TNEF_VERSION, ATT_OEM_CODEPAGE = 0x9006, 0x9007


def pad4(data: bytes) -> bytes:
    return data + b"\x00" * (-len(data) % 4)


def attribute(level: int, ident: int, data: bytes, kind: int = 0x0006) -> bytes:
    """One TNEF attribute with a correct checksum."""
    header = struct.pack("<BHHI", level, ident, kind, len(data))
    return header + data + struct.pack("<H", sum(data) & 0xFFFF)


def prop_string8(prop_id: int, text: str, codec: str = "cp1252") -> bytes:
    return _variable(PT_STRING8, prop_id, text.encode(codec) + b"\x00")


def prop_unicode(prop_id: int, text: str) -> bytes:
    return _variable(PT_UNICODE, prop_id, text.encode("utf-16-le") + b"\x00\x00")


def prop_binary(prop_id: int, data: bytes) -> bytes:
    return _variable(PT_BINARY, prop_id, data)


def prop_object(prop_id: int, data: bytes) -> bytes:
    return _variable(PT_OBJECT, prop_id, data)


def prop_long(prop_id: int, value: int) -> bytes:
    return struct.pack("<HHI", PT_LONG, prop_id, value)


def prop_boolean(prop_id: int, value: bool) -> bytes:
    return struct.pack("<HHHH", PT_BOOLEAN, prop_id, int(value), 0)  # padded to 4 bytes


def prop_short_multi(prop_id: int, values: list[int]) -> bytes:
    body = struct.pack(f"<{len(values)}H", *values)
    return struct.pack("<HHI", PT_SHORT | 0x1000, prop_id, len(values)) + pad4(body)


def prop_named_binary(guid_prefix: int, name: str, data: bytes) -> bytes:
    """A named (string-named) binary property, to be walked past by the decoder."""
    encoded = name.encode("utf-16-le") + b"\x00\x00"
    return (
        struct.pack("<HH", PT_BINARY, 0x8000)
        + bytes([guid_prefix]) * 16
        + struct.pack("<II", 1, len(encoded))
        + pad4(encoded)
        + struct.pack("<II", 1, len(data))
        + pad4(data)
    )


def _variable(prop_type: int, prop_id: int, data: bytes) -> bytes:
    return struct.pack("<HHII", prop_type, prop_id, 1, len(data)) + pad4(
        data
    )  # count=1, length, data


def mapi_block(*properties: bytes) -> bytes:
    return struct.pack("<I", len(properties)) + b"".join(properties)


def file_attachment(
    name: str,
    content: bytes,
    *,
    short_name: str | None = None,
    mime_tag: str | None = None,
    unicode_name: bool = True,
) -> bytes:
    """The attributes of one by-value attachment, as Outlook writes them: rendering data, then the
    MAPI attachment block (long file name, 8.3 name, content)."""
    props = [
        prop_unicode(PR_ATTACH_LONG_FILENAME, name)
        if unicode_name
        else prop_string8(PR_ATTACH_LONG_FILENAME, name),
        prop_string8(PR_ATTACH_FILENAME, short_name or name[:8]),
        prop_long(PR_ATTACH_METHOD, 1),
        prop_binary(PR_ATTACH_DATA, content),
    ]
    if mime_tag is not None:
        props.append(prop_string8(PR_ATTACH_MIME_TAG, mime_tag))
    return attribute(LVL_ATTACHMENT, ATT_ATTACH_RENDDATA, b"\x01\x00" + b"\x00" * 12) + attribute(
        LVL_ATTACHMENT, ATT_ATTACHMENT, mapi_block(*props)
    )


def legacy_attachment(title: str, content: bytes) -> bytes:
    """An attachment in the pre-MAPI form: attAttachTitle + attAttachData only."""
    return (
        attribute(LVL_ATTACHMENT, ATT_ATTACH_RENDDATA, b"\x01\x00" + b"\x00" * 12)
        + attribute(LVL_ATTACHMENT, ATT_ATTACH_TITLE, title.encode("cp1252") + b"\x00", 0x0001)
        + attribute(LVL_ATTACHMENT, ATT_ATTACH_DATA, content)
    )


def raw_attachment(*props: bytes) -> bytes:
    """An attachment whose MAPI block is exactly ``props`` (embedded messages, OLE objects...)."""
    return attribute(LVL_ATTACHMENT, ATT_ATTACH_RENDDATA, b"\x01\x00" + b"\x00" * 12) + attribute(
        LVL_ATTACHMENT, ATT_ATTACHMENT, mapi_block(*props)
    )


def tnef(
    *parts: bytes,
    message_props: list[bytes] | None = None,
    codepage: int | None = 1252,
    legacy_body: bytes | None = None,
) -> bytes:
    """A TNEF stream: header, version, OEM code page, message properties, then ``parts`` (the
    attachment attributes from :func:`file_attachment` and friends)."""
    out = struct.pack("<IH", SIGNATURE, 0x1234)
    out += attribute(LVL_MESSAGE, ATT_TNEF_VERSION, struct.pack("<I", 0x10000))
    if codepage is not None:
        out += attribute(LVL_MESSAGE, ATT_OEM_CODEPAGE, struct.pack("<II", codepage, 0))
    if legacy_body is not None:
        out += attribute(LVL_MESSAGE, ATT_BODY, legacy_body, 0x0008)
    if message_props:
        out += attribute(LVL_MESSAGE, ATT_MAPI_PROPS, mapi_block(*message_props))
    return out + b"".join(parts)


def rtf_stored(rtf: bytes) -> bytes:
    """``rtf`` as a PR_RTF_COMPRESSED value in the stored (uncompressed, ``MELA``) form."""
    return struct.pack("<II4sI", len(rtf) + 12, len(rtf), b"MELA", 0) + rtf


def rtf_literal(rtf: bytes) -> bytes:
    """``rtf`` as an LZFu stream made of literals only, plus the end marker. This exercises the
    control-bit and dictionary-write logic; real back references are in the fixed vector below."""
    end = (207 + len(rtf)) & 0xFFF  # the end marker refers to the dictionary write position
    marker = bytes([end >> 4, (end & 0xF) << 4])
    stream = bytearray()
    chunks = [rtf[i : i + 8] for i in range(0, len(rtf), 8)] or [b""]
    for index, chunk in enumerate(chunks):
        last = index == len(chunks) - 1
        if last and len(chunk) < 8:  # the marker takes the next flag of this control byte
            stream.append(1 << len(chunk))
            stream += chunk + marker
        else:
            stream.append(0)
            stream += chunk
            if last:  # a full final chunk: the marker needs a control byte of its own
                stream.append(0x01)
                stream += marker
    return struct.pack("<II4sI", len(stream) + 12, len(rtf), b"LZFu", 0) + bytes(stream)


#: ``{\rtf1\ansi\ansicpg1252\pard hello world\par}`` compressed by an independent LZFu encoder
#: (the ``compressed_rtf`` package): real back references into the initial dictionary.
HELLO_RTF = rb"{\rtf1\ansi\ansicpg1252\pard hello world\par}"
HELLO_RTF_LZFU = bytes.fromhex(
    "2e0000002d0000004c5a46753b35c6a303000a007263706731323542320af32068656c0900"
    "205a7705b06c0b310ac07d0fc0"
)
