"""The words that go with an accept / decline, and answering by LongId.

[MS-ASCMD] 2.2.3.163: "If a SendResponse node is present with an airsyncbase:Body element, the
email will include the specified body" -- the attendee's note to the organizer ("running ten
minutes late"). It reaches the organizer as the REPLY's COMMENT ([MS-OXCICAL] 2.1.3.1.1.20.5) and
as the body of the mail, for an answer to the meeting and for an answer to one occurrence alike.
``search:LongId`` ([MS-ASCMD] 2.2.3.98.2) names the meeting request a Search listed, in place of
CollectionId + RequestId.
"""

from __future__ import annotations

from typing import Any

from imip_shapes import GOOGLE_ORGANIZER, deliver_raw, google_mail, outlook_mail
from pyexchangeserver.eas.wbxml import Element
from scenarios.devices import Mail, World, eas_text


def _answer(
    world: World,
    *,
    response: int = 1,
    folder: str = "Inbox",
    request_id: str | None = None,
    long_id: str | None = None,
    instance_id: str | None = None,
    send_response: bool = False,
    body: str | None = None,
    body_type: int = 1,
) -> Element:
    """A MeetingResponse Request as the XSD lays it out; returns the ``Result``."""
    request = Element("MeetingResponse", "MeetingResponse")
    entry = request.add(Element("MeetingResponse", "Request"))
    entry.add(Element("MeetingResponse", "UserResponse", text=str(response)))
    if request_id is not None:
        entry.add(Element("MeetingResponse", "CollectionId", text=world.iphone.folder_id(folder)))
        entry.add(Element("MeetingResponse", "RequestId", text=request_id))
    if long_id is not None:
        entry.add(Element("Search", "LongId", text=long_id))
    if instance_id is not None:
        entry.add(Element("MeetingResponse", "InstanceId", text=instance_id))
    if send_response:
        send = entry.add(Element("MeetingResponse", "SendResponse"))
        if body is not None:
            holder = send.add(Element("AirSyncBase", "Body"))
            holder.add(Element("AirSyncBase", "Type", text=str(body_type)))
            holder.add(Element("AirSyncBase", "Data", text=body))
    return request


async def _send(world: World, request: Element) -> dict[str, str]:
    answer = await world.iphone.eas.send("MeetingResponse", request)
    assert answer is not None
    result = answer.find("Result")
    assert result is not None
    return {child.tag: child.text or "" for child in result.children}


def _the_reply(world: World) -> Mail:
    (reply,) = world.relayed()
    return reply


def _plain_body(reply: Mail) -> str:
    part = next(p for p in reply.headers.walk() if p.get_content_type() == "text/plain")
    payload = part.get_payload(decode=True)
    assert isinstance(payload, bytes)
    return payload.decode().strip()


def _deliver(world: World, raw: bytes) -> None:
    deliver_raw(world.server.factory, world.address, raw)


async def _google_request(world: World, **calendar: Any) -> str:
    deliver_raw(
        world.server.factory,
        world.address,
        google_mail(world.address, summary="Standup", uid="c16-comment", **calendar),
    )
    (request,) = await world.iphone.sync("Inbox")
    return request.server_id


async def test_c16_the_attendees_words_reach_the_organizer_with_the_answer(world: World) -> None:
    request_id = await _google_request(world)

    result = await _send(
        world,
        _answer(
            world,
            response=3,
            request_id=request_id,
            send_response=True,
            body="Sorry, clash with the planning offsite; try next week, please.",
        ),
    )

    assert result["Status"] == "1"
    reply = _the_reply(world)
    assert reply.method == "REPLY" and reply.to == [GOOGLE_ORGANIZER]
    assert reply.subject == "Declined: Standup"
    text = "Sorry, clash with the planning offsite; try next week, please."
    escaped = text.replace(",", "\\,").replace(";", r"\;")
    assert reply.line("COMMENT:") == f"COMMENT:{escaped}"
    assert reply.line("DESCRIPTION:") == f"DESCRIPTION:{escaped}"  # Outlook reads either
    assert "PARTSTAT=DECLINED" in reply.line("ATTENDEE")
    # a mail client reads the words too: worded for the answer, the attendee's own text last
    assert "has declined this meeting." in _plain_body(reply)
    assert _plain_body(reply).rstrip().endswith(text)


async def test_c16_an_html_body_is_sent_as_the_text_it_renders_to(world: World) -> None:
    request_id = await _google_request(world)
    await _send(
        world,
        _answer(
            world,
            request_id=request_id,
            send_response=True,
            body="<html><body><p>See you <b>there</b></p><p>Bring slides</p></body></html>",
            body_type=2,
        ),
    )
    reply = _the_reply(world)
    # Two <p> paragraphs are two paragraphs (a blank line between), as on every other surface.
    assert reply.line("COMMENT:") == "COMMENT:See you there\\n\\nBring slides"
    assert _plain_body(reply).rstrip().endswith("See you there\n\nBring slides")


async def test_c16_send_response_without_a_body_sends_the_answer_alone(world: World) -> None:
    request_id = await _google_request(world)
    await _send(world, _answer(world, request_id=request_id, send_response=True))
    reply = _the_reply(world)
    assert "COMMENT" not in reply.ical
    assert "PARTSTAT=ACCEPTED" in reply.line("ATTENDEE")


async def test_c16_the_iphone_answer_with_no_send_response_still_has_no_comment(
    world: World,
) -> None:
    request_id = await _google_request(world)
    await _send(world, _answer(world, request_id=request_id))
    assert "COMMENT" not in _the_reply(world).ical


async def test_c16_the_words_go_with_an_answer_to_one_occurrence(world: World) -> None:
    _deliver(
        world,
        outlook_mail(
            world.address,
            uid="c16-comment-series",
            summary="Weekly review",
            rrule="FREQ=WEEKLY;COUNT=6",
        ),
    )
    await world.iphone.sync("Inbox")
    (series,) = await world.iphone.sync("Calendar")

    result = await _send(
        world,
        _answer(
            world,
            response=3,
            folder="Calendar",
            request_id=series.server_id,
            instance_id="2026-10-27T11:00:00.000Z",
            send_response=True,
            body="Out that week",
        ),
    )

    assert result["Status"] == "1"
    reply = _the_reply(world)
    assert reply.line("RECURRENCE-ID").endswith(":20261027T110000")  # Outlook's own spelling
    assert reply.line("COMMENT:") == "COMMENT:Out that week"


async def test_c16_a_meeting_request_can_be_answered_by_its_long_id(world: World) -> None:
    request_id = await _google_request(world)
    long_id = f"{world.iphone.folder_id('Inbox')}:{request_id}"  # what a Search result lists

    result = await _send(
        world,
        _answer(world, long_id=long_id, send_response=True, body="Count me in"),
    )

    assert result["Status"] == "1" and result["CalendarId"]
    assert "RequestId" not in result  # the request named none
    (event,) = await world.iphone.sync("Calendar")
    assert event.server_id == result["CalendarId"] and event.get("ResponseType") == "3"
    assert _the_reply(world).line("COMMENT:") == "COMMENT:Count me in"
    assert eas_text(event, "Subject") == "Standup"
    # answered, so the request left the Inbox (as when answered by RequestId)
    assert (await world.iphone.sync("Inbox")).deleted == [request_id]


async def test_c16_a_long_id_that_names_nothing_is_an_invalid_request(world: World) -> None:
    await _google_request(world)
    folder = world.iphone.folder_id("Inbox")
    for junk in ("", "nonsense", f"{folder}:", f"{folder}:999999", f"abc:{folder}", "1:2:3"):
        result = await _send(world, _answer(world, long_id=junk))
        assert result["Status"] == "2", junk
    assert world.relayed() == []  # and nobody was told anything


async def test_c16_collection_and_request_ids_win_over_a_long_id(world: World) -> None:
    request_id = await _google_request(world)
    result = await _send(
        world, _answer(world, request_id=request_id, long_id="999:999", send_response=True)
    )
    assert result["Status"] == "1" and result["RequestId"] == request_id


async def test_c16_a_mime_or_empty_body_sends_no_comment(world: World) -> None:
    """Only a plain-text (1) or HTML (2) body is text to send; a Type 4 MIME body, an empty Data
    and an HTML body with no text are not."""
    bodies = [(4, "From: x\r\n\r\nhello"), (1, ""), (2, "<p></p>")]
    for index in range(len(bodies)):
        deliver_raw(
            world.server.factory,
            world.address,
            google_mail(world.address, summary=f"Standup {index}", uid=f"c16-nobody-{index}"),
        )
    requests = await world.iphone.sync("Inbox")
    assert len(requests.added) == len(bodies)
    for request, (kind, data) in zip(requests.added, bodies, strict=True):
        await _send(
            world,
            _answer(
                world,
                request_id=request.server_id,
                send_response=True,
                body=data,
                body_type=kind,
            ),
        )
    assert len(world.relayed()) == len(bodies)
    assert all("COMMENT" not in reply.ical for reply in world.relayed())
