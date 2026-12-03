"""A client that writes the reply verb alone gets the time stamped.

macOS Mail marks a reply with an EWS UpdateItem that sets PidTagLastVerbExecuted (0x1081, 102) and
NOT PidTagLastVerbExecutionTime (0x1082). The server stamps its own UTC time with the verb, so EAS
serves ``email2:LastVerbExecutionTime`` for the item too; a time the client sends wins; and the
server-side answers (ReplyToItem ...) keep setting both themselves.
"""

from __future__ import annotations

from datetime import UTC, datetime
from xml.sax.saxutils import escape

from mail.test_reply_state import (
    _OWNER,
    Fixture,
    _email2,
    _extended,
    _m,
    _respond,
    _seed,
    ews,  # noqa: F401  (the fixture)
)
from pyexchangeserver import replystate
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.items import encode_item_id
from pyexchangeserver.store import Item


def _set_tag(tag: str, type_: str, value: str) -> str:
    return (
        f'<t:SetItemField><t:ExtendedFieldURI PropertyTag="{tag}" PropertyType="{type_}"/>'
        f'<t:Message><t:ExtendedProperty><t:ExtendedFieldURI PropertyTag="{tag}" '
        f'PropertyType="{type_}"/><t:Value>{value}</t:Value></t:ExtendedProperty></t:Message>'
        "</t:SetItemField>"
    )


async def _update(c: EwsClient, item_id: str, *updates: str) -> None:
    change_key = await c._current_change_key(item_id, "ItemId", c.get_item)
    body = (
        '<m:UpdateItem ConflictResolution="AlwaysOverwrite" MessageDisposition="SaveOnly">'
        f'<m:ItemChanges><t:ItemChange><t:ItemId Id="{escape(item_id)}" ChangeKey="{change_key}"/>'
        f"<t:Updates>{''.join(updates)}</t:Updates></t:ItemChange></m:ItemChanges></m:UpdateItem>"
    )
    response = await c.call(body)
    (message,) = response.findall(f"{_m('ResponseMessages')}/{_m('UpdateItemResponseMessage')}")
    assert message.get("ResponseClass") == "Success"


async def test_t1_the_verb_alone_is_stamped_with_the_servers_time(ews: Fixture) -> None:  # noqa: F811
    factory, client = ews
    box, mid, _before = _seed(factory)
    c = EwsClient(client, username=_OWNER, password="pw")
    item_id = encode_item_id(box, mid)
    started = datetime.now(UTC).replace(microsecond=0)
    await _update(c, item_id, _set_tag("0x1081", "Integer", "102"))
    found = await _extended(c, item_id)
    assert found["0x1081"] == "102"
    stamped = datetime.fromisoformat(found["0x1082"].replace("Z", "+00:00"))
    assert 0 <= (stamped - started).total_seconds() < 120
    # EAS serves both elements, the time in the EAS format.
    served = _email2(factory, mid)
    assert served["LastVerbExecuted"] == "1"
    assert served["LastVerbExecutionTime"].endswith("Z")
    assert served["LastVerbExecutionTime"][:10] == found["0x1082"][:10]


async def test_t1_a_time_the_client_sends_wins(ews: Fixture) -> None:  # noqa: F811
    factory, client = ews
    box, mid, _before = _seed(factory)
    c = EwsClient(client, username=_OWNER, password="pw")
    item_id = encode_item_id(box, mid)
    await _update(
        c,
        item_id,
        _set_tag("0x1081", "Integer", "103"),
        _set_tag("0x1082", "SystemTime", "2026-10-17T09:00:00Z"),
    )
    assert await _extended(c, item_id) == {"0x1081": "103", "0x1082": "2026-10-17T09:00:00Z"}
    assert _email2(factory, mid)["LastVerbExecutionTime"] == "2026-10-17T09:00:00.000Z"


async def test_t1_the_same_verb_again_keeps_its_time(ews: Fixture) -> None:  # noqa: F811
    factory, client = ews
    box, mid, _before = _seed(factory)
    c = EwsClient(client, username=_OWNER, password="pw")
    item_id = encode_item_id(box, mid)
    await _update(
        c,
        item_id,
        _set_tag("0x1081", "Integer", "102"),
        _set_tag("0x1082", "SystemTime", "2026-10-17T09:00:00Z"),
    )
    await _update(c, item_id, _set_tag("0x1081", "Integer", "102"))  # not a new reply
    assert (await _extended(c, item_id))["0x1082"] == "2026-10-17T09:00:00Z"
    await _update(c, item_id, _set_tag("0x1081", "Integer", "104"))  # a different verb: new time
    found = await _extended(c, item_id)
    assert found["0x1081"] == "104" and found["0x1082"] != "2026-10-17T09:00:00Z"


async def test_t1_server_side_answers_still_set_both_themselves(ews: Fixture) -> None:  # noqa: F811
    factory, client = ews
    box, mid, _before = _seed(factory)
    c = EwsClient(client, username=_OWNER, password="pw")
    item_id = encode_item_id(box, mid)
    await _respond(c, "ReplyToItem", item_id, "SendAndSaveCopy")
    found = await _extended(c, item_id)
    assert found["0x1081"] == "102" and found["0x1082"].endswith("Z")


def test_t1_stamp_client_verb_is_a_no_op_without_a_verb() -> None:
    item = Item(message_class="IPM.Note", subject="x")
    changes: dict[str, str | None] = {"ews:other": "1"}
    replystate.stamp_client_verb(item, changes)
    assert changes == {"ews:other": "1"}
    removed: dict[str, str | None] = {replystate.LAST_VERB_KEY: None}
    replystate.stamp_client_verb(item, removed)
    assert removed == {replystate.LAST_VERB_KEY: None}
