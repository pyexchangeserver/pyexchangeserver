"""An occurrence id over a recurring invitation MESSAGE answers nothing.

When the mailbox holds no calendar copy of a series (it was deleted), GetItem of the request
MESSAGE still hands out occurrence ids (FirstOccurrence, LastOccurrence...), made from the
message's own id. Answering one of them used to write an exception onto the message and mail the
organizer a REPLY for it. An invitation message is the whole series: an occurrence is answered on
the calendar copy ([MS-ASCMD] 2.2.3.92.1 says the same of an InstanceId, Status 2), so the Mac gets
ErrorInvalidReferenceItem, and nothing is written or queued, as on the iPhone and the web.
"""

from __future__ import annotations

import pytest
from sqlalchemy import select

from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.store import Item, ItemProperty, session_scope
from scenarios.devices import World, response_code

UID = "request-occurrence-ids-f15"


def _replies(world: World) -> list[str]:
    return [m.ical for m in world.relayed() if m.method == "REPLY"]


def _exceptions_of_requests(world: World) -> list[str | None]:
    with session_scope(world.server.factory) as session:
        return list(
            session.scalars(
                select(ItemProperty.value_text)
                .join(Item, Item.id == ItemProperty.item_id)
                .where(
                    Item.message_class.startswith("IPM.Schedule.Meeting"),
                    ItemProperty.prop_key == "eas:Calendar:_exceptions",
                )
            )
        )


async def _request_without_a_copy(world: World) -> str:
    """The id of the series' request in the Inbox, after the calendar copy was deleted."""
    world.deliver_request(
        uid=UID,
        summary="Weekly sync",
        start="20310304T090000Z",
        end="20310304T100000Z",
        rrule="FREQ=WEEKLY;COUNT=4;BYDAY=TU",
    )
    copy = await world.mac.item("calendar", "Weekly sync")
    await world.mac.delete(copy)
    (request,) = [
        i for i in await world.mac.items("inbox") if i.item_class == "IPM.Schedule.Meeting.Request"
    ]
    return request.item_id


async def _occurrence_ids(world: World, request_id: str) -> dict[str, str]:
    """The occurrence ids GetItem of the request message hands out, by container."""
    response = await world.mac.ews.call(
        "<m:GetItem><m:ItemShape><t:BaseShape>AllProperties</t:BaseShape></m:ItemShape>"
        f'<m:ItemIds><t:ItemId Id="{request_id}"/></m:ItemIds></m:GetItem>'
    )
    (message,) = response.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}GetItemResponseMessage")
    assert message.get("ResponseClass") == "Success", response_code(message)
    found: dict[str, str] = {}
    for container in ("FirstOccurrence", "LastOccurrence"):
        node = message.find(f".//{{{NS_T}}}{container}/{{{NS_T}}}ItemId")
        if node is not None:
            found[container] = node.get("Id") or ""
    return found


@pytest.mark.parametrize("answer", ["accept", "tentative", "decline"])
async def test_f15_an_occurrence_id_of_a_request_message_is_refused(
    world: World, answer: str
) -> None:
    request_id = await _request_without_a_copy(world)
    ids = await _occurrence_ids(world, request_id)
    assert ids.get("FirstOccurrence"), ids  # the server does hand such an id out
    before = _exceptions_of_requests(world)

    ews = world.mac.ews
    if answer == "decline":
        (message,) = await ews.decline_item(ids["FirstOccurrence"])
    else:
        (message,) = await ews.accept_item(ids["FirstOccurrence"], tentative=answer == "tentative")

    assert message.get("ResponseClass") == "Error"
    assert response_code(message) == "ErrorInvalidReferenceItem"
    assert message.find(f"{{{NS_M}}}Items") is not None
    assert _replies(world) == []  # no REPLY for it
    assert _exceptions_of_requests(world) == before  # no exception row on the message
    # the request is still in the Inbox, unanswered
    (still,) = [
        i for i in await world.mac.items("inbox") if i.item_class == "IPM.Schedule.Meeting.Request"
    ]
    assert still.item_id == request_id and not still.is_read
    assert await world.mac.items("calendar") == []  # and no copy was made


async def test_f15_the_request_message_itself_is_still_answered(world: World) -> None:
    """Only the occurrence ids are refused: the message's own id answers the series."""
    request_id = await _request_without_a_copy(world)

    (message,) = await world.mac.ews.accept_item(request_id)

    assert message.get("ResponseClass") == "Success", response_code(message)
    assert len(_replies(world)) == 1
