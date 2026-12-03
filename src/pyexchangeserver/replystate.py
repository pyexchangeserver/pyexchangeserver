"""The reply state of a message: what was last done with it (replied, replied to all, forwarded).

MAPI keeps it as PidTagLastVerbExecuted (0x1081, [MS-OXOMSG] 2.2.1.14: 102 reply to sender, 103
reply to all, 104 forward) and PidTagLastVerbExecutionTime (0x1082, 2.2.1.15). EAS serves the
same state as ``email2:LastVerbExecuted`` (0 unknown, 1 reply to sender, 2 reply to all,
3 forward) and
``email2:LastVerbExecutionTime`` ([MS-ASEMAIL] 2.2.2.44 / 2.2.2.45); the client shows its
replied / forwarded arrow from them. One pair of rows holds it for both protocols: the MAPI long and
an ISO-8601 UTC time. EWS reads and writes them as the two PropertyTag ExtendedFieldURIs (the key
mapping is :func:`pyexchangeserver.ews.extended_property.store_key`).
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy.orm import Session

from .store import Item, ItemProperty
from .store.constants import PT_UNICODE
from .store.service import touch_item

#: The stored MAPI long (as text) and time (``YYYY-MM-DDTHH:MM:SSZ``).
LAST_VERB_KEY = "mail:lastverb"
LAST_VERB_TIME_KEY = "mail:lastverbtime"

REPLY_TO_SENDER = 102
REPLY_TO_ALL = 103
FORWARD = 104

#: The MAPI verbs EAS can name, and the EAS value for each.
_EAS_VERB = {REPLY_TO_SENDER: 1, REPLY_TO_ALL: 2, FORWARD: 3}

#: PidTagLastVerbExecuted / ExecutionTime tags, for ExtendedFieldURI recognition.
TAG_LAST_VERB = 0x1081
TAG_LAST_VERB_TIME = 0x1082


def _stored(item: Item, key: str) -> str | None:
    return next((p.value_text for p in item.properties if p.prop_key == key), None)


def _set(item: Item, key: str, value: str) -> None:
    row = next((p for p in item.properties if p.prop_key == key), None)
    if row is not None:
        row.value_text = value
    else:
        item.properties.append(ItemProperty(prop_key=key, prop_type=PT_UNICODE, value_text=value))


def _stamp(when: datetime | None = None) -> str:
    """``when`` (default now) as the stored time, ``YYYY-MM-DDTHH:MM:SSZ`` in UTC."""
    return (when or datetime.now(UTC)).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def stamp_client_verb(
    item: Item, changes: dict[str, str | None], now: datetime | None = None
) -> None:
    """Complete a client's write of the reply verb with the time it happened, in ``changes``.

    macOS Mail marks a reply with an EWS UpdateItem that sets PidTagLastVerbExecuted (0x1081, e.g.
    102) and NOT PidTagLastVerbExecutionTime (0x1082): left alone, the item would carry a verb and
    no time, and EAS would omit ``email2:LastVerbExecutionTime`` for it. So a request that writes
    the verb without writing the time in the same request gets the server's current UTC time stored
    with it (the same row and format as :func:`record_verb`). A time the client does send wins.
    Writing the verb a message already carries, when it already has a time, is not a new
    reply and keeps its time. ``changes`` is the request's ``{stored key: value}`` map for one
    item; the server's own :func:`record_verb` sets both rows itself and never comes through here.
    """
    verb = changes.get(LAST_VERB_KEY)
    if verb is None or LAST_VERB_TIME_KEY in changes:
        return
    if (_stored(item, LAST_VERB_KEY) or "").strip() == verb.strip() and _stored(
        item, LAST_VERB_TIME_KEY
    ):
        return
    changes[LAST_VERB_TIME_KEY] = _stamp(now)


def record_verb(session: Session, item: Item, verb: int, when: datetime | None = None) -> None:
    """Mark ``item`` as replied / forwarded now and bump its change number, so every device that
    syncs the folder gets a Change carrying the new state."""
    stamp = _stamp(when)
    _set(item, LAST_VERB_KEY, str(verb))
    _set(item, LAST_VERB_TIME_KEY, stamp)
    touch_item(session, item)


def eas_state(item: Item) -> tuple[int, datetime | None] | None:
    """``(email2:LastVerbExecuted, time)`` for an item with a reply state EAS can express, else
    None (no state, or a verb such as Print / Save that has no EAS value)."""
    raw = (_stored(item, LAST_VERB_KEY) or "").strip()
    if not raw.isdigit() or int(raw) not in _EAS_VERB:
        return None
    when: datetime | None = None
    text = (_stored(item, LAST_VERB_TIME_KEY) or "").strip()
    if text:
        try:
            when = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if when.tzinfo is None:
                when = when.replace(tzinfo=UTC)
        except ValueError:
            when = None
    return _EAS_VERB[int(raw)], when
