"""EAS protocol constants ([MS-ASHTTP], [MS-ASCMD]).

Command codes and parameter tags for the base64 query value, the command-name
strings used in plain query values and the OPTIONS ``MS-ASProtocolCommands``
header, and the advertised protocol versions.
"""

from __future__ import annotations

import enum


class Command(enum.IntEnum):
    """EAS command codes ([MS-ASHTTP] 2.2.1.1.1.1.2)."""

    SYNC = 0
    SEND_MAIL = 1
    SMART_FORWARD = 2
    SMART_REPLY = 3
    GET_ATTACHMENT = 4
    FOLDER_SYNC = 9
    FOLDER_CREATE = 10
    FOLDER_DELETE = 11
    FOLDER_UPDATE = 12
    MOVE_ITEMS = 13
    GET_ITEM_ESTIMATE = 14
    MEETING_RESPONSE = 15
    SEARCH = 16
    SETTINGS = 17
    PING = 18
    ITEM_OPERATIONS = 19
    PROVISION = 20
    RESOLVE_RECIPIENTS = 21
    VALIDATE_CERT = 22
    FIND = 23


#: Command <-> wire name (plain ``Cmd=`` value and OPTIONS header token).
COMMAND_NAMES: dict[Command, str] = {
    Command.SYNC: "Sync",
    Command.SEND_MAIL: "SendMail",
    Command.SMART_FORWARD: "SmartForward",
    Command.SMART_REPLY: "SmartReply",
    Command.GET_ATTACHMENT: "GetAttachment",
    Command.FOLDER_SYNC: "FolderSync",
    Command.FOLDER_CREATE: "FolderCreate",
    Command.FOLDER_DELETE: "FolderDelete",
    Command.FOLDER_UPDATE: "FolderUpdate",
    Command.MOVE_ITEMS: "MoveItems",
    Command.GET_ITEM_ESTIMATE: "GetItemEstimate",
    Command.MEETING_RESPONSE: "MeetingResponse",
    Command.SEARCH: "Search",
    Command.SETTINGS: "Settings",
    Command.PING: "Ping",
    Command.ITEM_OPERATIONS: "ItemOperations",
    Command.PROVISION: "Provision",
    Command.RESOLVE_RECIPIENTS: "ResolveRecipients",
    Command.VALIDATE_CERT: "ValidateCert",
    Command.FIND: "Find",
}
NAME_TO_COMMAND: dict[str, Command] = {name: cmd for cmd, name in COMMAND_NAMES.items()}


class ParamTag(enum.IntEnum):
    """Base64 query command-parameter tags ([MS-ASHTTP] 2.2.1.1.1.1.3)."""

    ATTACHMENT_NAME = 0
    COLLECTION_ID = 1
    ITEM_ID = 3
    LONG_ID = 4
    OCCURRENCE = 6
    OPTIONS = 7
    USER = 8


PARAM_NAMES: dict[ParamTag, str] = {
    ParamTag.ATTACHMENT_NAME: "AttachmentName",
    ParamTag.COLLECTION_ID: "CollectionId",
    ParamTag.ITEM_ID: "ItemId",
    ParamTag.LONG_ID: "LongId",
    ParamTag.OCCURRENCE: "Occurrence",
    ParamTag.OPTIONS: "Options",
    ParamTag.USER: "User",
}
NAME_TO_PARAM: dict[str, ParamTag] = {name: tag for tag, name in PARAM_NAMES.items()}


def version_to_int(version: str) -> int:
    """ "16.1" -> 161, "14.1" -> 141 (the base64 Protocol version byte)."""
    major, minor = version.split(".", 1)
    return int(major) * 10 + int(minor)


def int_to_version(value: int) -> str:
    """161 -> "16.1"."""
    return f"{value // 10}.{value % 10}"


#: Versions advertised in the OPTIONS MS-ASProtocolVersions header. We target
#: 16.1 (with 16.0, near-identical); 14.1 can be added later if a device needs it.
SUPPORTED_VERSIONS: tuple[str, ...] = ("16.0", "16.1")

#: MS-Server-ActiveSync response header value.
SERVER_VERSION = "16.1"


def version_at_least(version: str | None, minimum: str) -> bool:
    """Whether a request's protocol version is at least ``minimum`` ("16.0").

    A request that names no version (the plain-text query form carries it only in the
    ``MS-ASProtocolVersion`` header, which the server does not read) is treated as the server's
    own version, :data:`SERVER_VERSION` -- the behaviour every such request has always had.
    """
    try:
        return version_to_int(version or SERVER_VERSION) >= version_to_int(minimum)
    except ValueError:
        return version_to_int(SERVER_VERSION) >= version_to_int(minimum)
