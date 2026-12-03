"""``calendar:MyResponseType`` through the item response shape.

Two bundle branches met here: the attendee's answer per occurrence (``t:MyResponseType`` on the
Default / AllProperties path, ``NoResponseReceived`` until answered, omitted for a personal
appointment) and the ItemShape model (macOS ExchangeSync asks ``IdOnly`` plus FieldURIs). The
element must come from ONE place, so the same value reaches a client however it asks:

* ``IdOnly`` + ``calendar:MyResponseType`` is the ItemId and exactly that child, with the answer the
  Default path gives -- an occurrence answered on its own shows its own, whether it is named by an
  ``OccurrenceItemId`` or by the occurrence's ItemId;
* the meeting request message's ``MyResponseType`` / ``ResponseType`` / ``HasBeenProcessed`` agree
  with the calendar copy (and, for a request that names one occurrence, with that occurrence);
* the element appears once and in schema order on every path.
"""

from __future__ import annotations

from xml.etree.ElementTree import Element

from pyexchangeserver.ews.soap import NS_M, NS_T
from scenarios.devices import (
    World,
    _occurrence_reference,
    mac_occurrence,
    occurrence_infos,
    occurrence_item,
    response_code,
)
from scenarios.test_my_response_type import NOT_YET, _series_of_three
from scenarios.test_outlook_occurrence_replies import SUBJECT, deliver_outlook_series
from xsd_sequences import in_schema_order

MINE = "calendar:MyResponseType"
REQUEST_FIELDS = ("meeting:HasBeenProcessed", "meeting:ResponseType", MINE)


def _names(node: Element) -> list[str]:
    return [child.tag.rsplit("}", 1)[-1] for child in node]


def _uris(*names: str) -> str:
    return "".join(f'<t:FieldURI FieldURI="{name}"/>' for name in names)


async def _ask(world: World, reference: str, *uris: str, base: str = "IdOnly") -> Element:
    """GetItem of ONE reference (``t:ItemId`` / ``t:OccurrenceItemId`` XML) in the given shape:
    the single item element of the answer."""
    response = await world.mac.ews.call(
        f"<m:GetItem><m:ItemShape><t:BaseShape>{base}</t:BaseShape>"
        f"<t:AdditionalProperties>{_uris(*uris)}</t:AdditionalProperties></m:ItemShape>"
        f"<m:ItemIds>{reference}</m:ItemIds></m:GetItem>"
    )
    (message,) = response.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}GetItemResponseMessage")
    assert message.get("ResponseClass") == "Success", response_code(message)
    items = message.find(f"{{{NS_M}}}Items")
    assert items is not None
    (item,) = list(items)
    return item


def _by_id(item_id: str) -> str:
    return f'<t:ItemId Id="{item_id}"/>'


def _mine(node: Element) -> list[str]:
    """Every MyResponseType the item element carries (there must be one, or none)."""
    return [child.text or "" for child in node if child.tag == f"{{{NS_T}}}MyResponseType"]


async def _find_calendar(world: World, base: str, *uris: str) -> dict[str, Element]:
    """FindItem over the Calendar folder in the given shape: the items by Subject."""
    response = await world.mac.ews.call(
        f'<m:FindItem Traversal="Shallow"><m:ItemShape><t:BaseShape>{base}</t:BaseShape>'
        f"<t:AdditionalProperties>{_uris(*uris)}</t:AdditionalProperties></m:ItemShape>"
        '<m:ParentFolderIds><t:DistinguishedFolderId Id="calendar"/></m:ParentFolderIds>'
        "</m:FindItem>"
    )
    found = response.findall(f".//{{{NS_T}}}Items/{{{NS_T}}}CalendarItem")
    return {node.findtext(f"{{{NS_T}}}Subject") or "": node for node in found}


async def test_idonly_my_response_type_is_each_occurrences_own_answer(world: World) -> None:
    series = await _series_of_three(world)
    first = occurrence_item(await mac_occurrence(world.mac, series, 1))
    second = occurrence_item(await mac_occurrence(world.mac, series, 2))
    third = occurrence_item(await mac_occurrence(world.mac, series, 3))
    await world.mac.ews.accept_item(first.item_id)
    await world.mac.ews.accept_item(second.item_id, tentative=True)
    expected = {1: "Accept", 2: "Tentative", 3: NOT_YET}

    for index, ids in ((1, first), (2, second), (3, third)):
        # Named by the series and the instance ...
        by_index = await _ask(world, _occurrence_reference(series, index), MINE)
        assert _names(by_index) == ["ItemId", "MyResponseType"], index
        assert _mine(by_index) == [expected[index]], index
        # ... and by the occurrence's own ItemId, the one GetItem gave it.
        by_id = await _ask(world, _by_id(ids.item_id), MINE)
        assert _names(by_id) == ["ItemId", "MyResponseType"], index
        assert _mine(by_id) == [expected[index]], index
        # The Default path says the same, once.
        full = await _ask(world, _occurrence_reference(series, index), base="AllProperties")
        assert _mine(full) == [expected[index]], index

    # Nobody answered the series as a whole, whichever way it is asked.
    master = await _ask(world, _by_id(series.item_id), MINE)
    assert _names(master) == ["ItemId", "MyResponseType"]
    assert _mine(master) == [NOT_YET]


async def test_an_exception_of_an_outlook_series_answers_through_its_item_id(
    world: World,
) -> None:
    deliver_outlook_series(world)
    series = await world.mac.item("calendar", SUBJECT)
    first, second = occurrence_infos(series, "ModifiedOccurrences")
    assert _mine(await _ask(world, _by_id(first["Id"]), MINE)) == [NOT_YET]

    await world.mac.ews.accept_item(first["Id"])

    answered = await _ask(world, _by_id(first["Id"]), MINE, "item:Subject")
    assert _names(answered) == ["ItemId", "Subject", "MyResponseType"]
    assert _mine(answered) == ["Accept"]
    assert _mine(await _ask(world, _by_id(second["Id"]), MINE)) == [NOT_YET]  # its neighbour
    assert _mine(await _ask(world, _by_id(series.item_id), MINE)) == [NOT_YET]  # the series


async def test_the_request_message_and_its_calendar_copy_agree_through_the_shape(
    world: World,
) -> None:
    await _series_of_three(world)
    (request,) = [
        i for i in await world.mac.items("inbox") if i.item_class.endswith("Meeting.Request")
    ]

    async def both() -> tuple[Element, Element]:
        message = await _ask(world, _by_id(request.item_id), *REQUEST_FIELDS)
        copy = (await world.mac.item("calendar", SUBJECT)).item_id
        return message, await _ask(world, _by_id(copy), MINE)

    message, copy = await both()
    assert _names(message) == in_schema_order("MeetingRequestMessageType", _names(message))
    assert _names(message)[1:] == ["HasBeenProcessed", "ResponseType", "MyResponseType"]
    assert message.findtext(f"{{{NS_T}}}HasBeenProcessed") == "false"
    assert message.findtext(f"{{{NS_T}}}ResponseType") == NOT_YET
    assert _mine(message) == _mine(copy) == [NOT_YET]

    await world.mac.ews.accept_item(request.item_id, tentative=True)
    (answered_request,) = [
        i
        for folder in ("inbox", "deleteditems")
        for i in await world.mac.items(folder)
        if i.item_class.endswith("Meeting.Request")
    ]
    message = await _ask(world, _by_id(answered_request.item_id), *REQUEST_FIELDS)
    copy = await _ask(world, _by_id((await world.mac.item("calendar", SUBJECT)).item_id), MINE)
    assert message.findtext(f"{{{NS_T}}}HasBeenProcessed") == "true"
    assert message.findtext(f"{{{NS_T}}}ResponseType") == "Tentative"
    assert _mine(message) == _mine(copy) == ["Tentative"]


async def test_an_occurrence_request_message_follows_its_occurrence_through_the_shape(
    world: World,
) -> None:
    """The same value on all three of a request's answer-bearing properties -- here for a request
    that names ONE occurrence, answered on its own while the series and its neighbour are not."""
    deliver_outlook_series(world)
    series = await world.mac.item("calendar", SUBJECT)
    first = occurrence_infos(series, "ModifiedOccurrences")[0]
    await world.mac.ews.accept_item(first["Id"])

    requests = [
        i
        for folder in ("inbox", "deleteditems")
        for i in await world.mac.items(folder)
        if i.item_class == "IPM.Schedule.Meeting.Request"
    ]
    seen: dict[str, tuple[str | None, str | None, list[str]]] = {}
    for request in requests:
        node = await _ask(world, _by_id(request.item_id), *REQUEST_FIELDS)
        assert _names(node)[1:] == ["HasBeenProcessed", "ResponseType", "MyResponseType"]
        seen[request.fields["Start"]] = (
            node.findtext(f"{{{NS_T}}}HasBeenProcessed"),
            node.findtext(f"{{{NS_T}}}ResponseType"),
            _mine(node),
        )

    assert seen == {
        "2026-10-20T11:00:00Z": ("true", "Accept", ["Accept"]),  # the occurrence answered alone
        "2026-10-27T12:00:00Z": ("false", NOT_YET, [NOT_YET]),  # its unanswered neighbour
        "2026-10-20T10:00:00Z": ("false", NOT_YET, [NOT_YET]),  # the series, answered by nobody
    }


async def test_organizer_and_personal_appointment_through_the_shape(world: World) -> None:
    for subject, invitations in (("Mine", "SendToAllAndSaveCopy"), ("Solo", "SendToNone")):
        (created,) = await world.mac.ews.create_calendar_meeting(
            subject,
            "2026-10-20T10:00:00Z",
            "2026-10-20T11:00:00Z",
            required=["bob@example.net"] if subject == "Mine" else [],
            send_meeting_invitations=invitations,
        )
        assert created.get("ResponseClass") == "Success"
    mine = await world.mac.item("calendar", "Mine")
    solo = await world.mac.item("calendar", "Solo")

    organized = await _ask(world, _by_id(mine.item_id), MINE)
    assert _names(organized) == ["ItemId", "MyResponseType"]
    assert _mine(organized) == ["Organizer"]
    personal = await _ask(world, _by_id(solo.item_id), MINE)
    assert _names(personal) == ["ItemId"]  # a personal appointment has no response to give

    # FindItem asks the same, per item.
    found = await _find_calendar(world, "IdOnly", "item:Subject", MINE)
    assert _names(found["Mine"]) == ["ItemId", "Subject", "MyResponseType"]
    assert _mine(found["Mine"]) == ["Organizer"]
    assert _names(found["Solo"]) == ["ItemId", "Subject"]
