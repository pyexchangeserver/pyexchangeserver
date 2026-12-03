"""Parity for ONE occurrence of a meeting series the user organizes.

The same series three times on one server, then the same one-occurrence change once from each
front-end: the iPhone (EAS Sync Change with an ``InstanceId``), the Mac (EWS UpdateItem on the
occurrence's own id) and the web (the "This event" save and delete). The tests pin, for each, what
the calendar copy stores under ``eas:Calendar:_exceptions``, how many change numbers the write
spent, and what the organizer's iMIP says (METHOD, SEQUENCE, RECURRENCE-ID).

Where the three differ today, the test pins each as it is and says so in a comment: this is a pin,
not a statement that the difference is right. A refactor must keep every assertion here as it is;
a later fix changes a pin on purpose.

Also pinned: a stored occurrence record that is not an object. The Mac and the web already
read it as absent; the iPhone path used to fail on it (see ``test_f16_*`` at the end).
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import time
from pathlib import Path
from typing import Any

import pytest_asyncio
from sqlalchemy import select

from apple_clients import SyncCollection, iphone_eas, mac_ews, sync_request
from inprocess_server import Account as ServerAccount
from inprocess_server import InProcessServer
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.store import Item, session_scope
from pyexchangeserver.store.ids import current_watermark
from pyexchangeserver.store.properties import apply_property_changes
from scenarios.devices import (
    DEFAULT_ADDRESS,
    IPhone,
    Mac,
    OccurrenceEdit,
    World,
    mac_delete_occurrence,
    mac_edit_occurrence,
    occurrence_edit,
    response_code,
    set_field,
)

from .test_meetings_parity import (
    Meetings,
    Sent,
    phone_meeting,
    shape,
)

EXCEPTIONS = "eas:Calendar:_exceptions"
#: The Monday 10 March 2031 occurrence (the series' second), and the one after it.
SECOND, THIRD = "20310310T090000Z", "20310317T090000Z"
SECOND_DOTTED, THIRD_DOTTED = "2031-03-10T09:00:00.000Z", "2031-03-17T09:00:00.000Z"
SERIES = {"phone": "Phone series", "mac": "Mac series", "web": "Web series"}


@pytest_asyncio.fixture
async def parity(tmp_path: Path) -> AsyncIterator[Meetings]:
    async with InProcessServer(
        tmp_path / "server", [ServerAccount(DEFAULT_ADDRESS)], web=True
    ) as server:
        iphone = IPhone(iphone_eas(server, DEFAULT_ADDRESS))
        await iphone.bring_up()
        mac = Mac(mac_ews(server, DEFAULT_ADDRESS))
        yield Meetings(World(server, DEFAULT_ADDRESS, iphone, mac, mac))


async def three_series(parity: Meetings) -> dict[str, str]:
    """Three identical weekly meetings (Mondays 9:00 London, ann and ben); returns the phone's
    ServerId of each (the Mac and the web find theirs by title)."""
    ids = {}
    for who, title in SERIES.items():
        ids[who] = await parity.iphone.add("Calendar", phone_meeting(title, weekly=True))
    return ids


def change_number(parity: Meetings, title: str) -> int:
    """How many change numbers the mailbox has allocated so far. The difference across one write
    is the number of bumps the write spent: the master's own, and those of anything else it stored
    (a Sent copy, say), which is what a device's next Sync sees move.
    ``title`` is unused; kept so a call reads as "the counter, around this series"."""
    with session_scope(parity.server.factory) as session:
        return current_watermark(session, parity.mailbox_id)


def stored(parity: Meetings, title: str) -> dict[str, Any]:
    raw = parity.bag(title).get(EXCEPTIONS)
    return json.loads(raw) if raw else {}


def seed_exceptions(parity: Meetings, title: str, exceptions: dict[str, object]) -> None:
    """Store ``exceptions`` as the series' raw exception map (as an older server, or a damaged
    row, would have left it). The change number moves with it, as any write's does."""
    with session_scope(parity.server.factory) as session:
        item = session.scalar(
            select(Item).where(Item.subject == title, Item.mailbox_id == parity.mailbox_id)
        )
        assert item is not None
        apply_property_changes(item, {EXCEPTIONS: json.dumps(exceptions)})


def uid_of(parity: Meetings, title: str) -> str:
    (item,) = parity.items(title)
    return next(p.value_text or "" for p in item.properties if p.prop_key == "eas:Calendar:UID")


def mails_about(parity: Meetings, title: str) -> list[Sent]:
    """What went to the guests about the series ``title``, as :func:`shape` (found by the
    series' UID: the titles of the three series are the only other difference, replaced here)."""
    uid = uid_of(parity, title)
    kept = []
    for mail in parity.world.relayed():
        if f"UID:{uid}" not in mail.lines("UID:"):
            continue
        sent = shape(mail)
        kept.append(
            Sent(
                sent.method,
                sent.to,
                sent.sequence,
                tuple(
                    line.replace(title, "Series").replace(f"Special {title}", "Special")
                    for line in sent.lines
                ),
            )
        )
    return kept


def lines_starting(sent: list[Sent], prefix: str) -> list[str]:
    return [line for m in sent for line in m.lines if line.startswith(prefix)]


async def mac_master(parity: Meetings, title: str):
    return await parity.world.mac.item("calendar", title)


async def edit_all_three(parity: Meetings, ids: dict[str, str]) -> dict[str, int]:
    """The same one-occurrence edit from each front-end: a new title and an hour later.
    Returns the change numbers each write spent."""
    spent = {}
    before = change_number(parity, SERIES["phone"])
    await parity.iphone.change(
        "Calendar",
        ids["phone"],
        occurrence_edit(
            SECOND_DOTTED,
            Subject="Special Phone series",
            StartTime="20310310T100000Z",
            EndTime="20310310T110000Z",
        ),
    )
    spent["phone"] = change_number(parity, SERIES["phone"]) - before
    before = change_number(parity, SERIES["mac"])
    master = await mac_master(parity, SERIES["mac"])
    message = await mac_edit_occurrence(
        parity.world.mac,
        master,
        2,
        set_field(
            "item:Subject", "<t:Subject>Special Mac series</t:Subject>", element="CalendarItem"
        ),
        set_field(
            "calendar:Start", "<t:Start>2031-03-10T10:00:00Z</t:Start>", element="CalendarItem"
        ),
        set_field("calendar:End", "<t:End>2031-03-10T11:00:00Z</t:End>", element="CalendarItem"),
        send="SendOnlyToAll",
    )
    assert response_code(message) == "NoError"
    spent["mac"] = change_number(parity, SERIES["mac"]) - before
    before = change_number(parity, SERIES["web"])
    parity.web_edit(
        parity.mid(SERIES["web"]),
        {
            "title": "Special Web series",
            "scope": "this",
            "start_time": time(10),
            "end_time": time(11),
            "occurrence": SECOND,
        },
        instance=SECOND,
    )
    spent["web"] = change_number(parity, SERIES["web"]) - before
    return spent


async def test_one_occurrence_edit_is_stored_and_mailed_alike_on_the_three(
    parity: Meetings,
) -> None:
    ids = await three_series(parity)
    sent_before = {who: len(mails_about(parity, title)) for who, title in SERIES.items()}
    spent = await edit_all_three(parity, ids)

    entries = {who: stored(parity, title) for who, title in SERIES.items()}
    # the one edited occurrence is the only entry, under the same key, on all three
    for who, found in entries.items():
        assert list(found) == [SECOND], who
    # what each keeps in the entry. The times and the title are the same on all three; the phone's
    # Change carries only those too (it names no other field), so the entries agree here.
    for who in SERIES:
        entry = entries[who][SECOND]
        assert isinstance(entry, dict)
        assert entry["Subject"] == f"Special {SERIES[who]}", who
        assert (entry["StartTime"], entry["EndTime"]) == ("20310310T100000Z", "20310310T110000Z")
    assert entries["phone"] == {
        SECOND: {
            "Subject": "Special Phone series",
            "StartTime": "20310310T100000Z",
            "EndTime": "20310310T110000Z",
        }
    }
    assert entries["mac"][SECOND] == {
        "Subject": "Special Mac series",
        "StartTime": "20310310T100000Z",
        "EndTime": "20310310T110000Z",
    }
    assert entries["web"][SECOND] == {
        "Subject": "Special Web series",
        "StartTime": "20310310T100000Z",
        "EndTime": "20310310T110000Z",
    }

    # change numbers the write spent, counted mailbox-wide: one on each (the master's bump)
    assert spent == {"phone": 1, "mac": 1, "web": 1}, spent

    # the organizer's iMIP for the occurrence: a REQUEST with RECURRENCE-ID and SEQUENCE 1
    new_mail = {
        who: mails_about(parity, title)[sent_before[who] :] for who, title in SERIES.items()
    }
    for who, sent in new_mail.items():
        assert [(m.method, m.sequence) for m in sent] == [("REQUEST", 1)], (who, sent)
        assert lines_starting(sent, "RECURRENCE-ID") == lines_starting(
            new_mail["phone"], "RECURRENCE-ID"
        )
        assert lines_starting(sent, "RECURRENCE-ID"), who
    assert new_mail["web"] == new_mail["phone"]
    assert new_mail["mac"] == new_mail["phone"]


async def test_one_occurrence_delete_is_stored_and_mailed_alike_on_the_three(
    parity: Meetings,
) -> None:
    ids = await three_series(parity)
    sent_before = {who: len(mails_about(parity, title)) for who, title in SERIES.items()}
    spent = {}
    before = change_number(parity, SERIES["phone"])
    await parity.iphone.delete("Calendar", ids["phone"], instance_id=THIRD_DOTTED)
    spent["phone"] = change_number(parity, SERIES["phone"]) - before
    before = change_number(parity, SERIES["mac"])
    master = await mac_master(parity, SERIES["mac"])
    message = await mac_delete_occurrence(
        parity.world.mac, master, 3, cancellations="SendOnlyToAll"
    )
    assert response_code(message) == "NoError"
    spent["mac"] = change_number(parity, SERIES["mac"]) - before
    before = change_number(parity, SERIES["web"])
    parity.web_delete(parity.mid(SERIES["web"]), scope="this", instance=THIRD)
    spent["web"] = change_number(parity, SERIES["web"]) - before

    for who, title in SERIES.items():
        assert stored(parity, title) == {THIRD: {"Deleted": True}}, who
    assert spent == {"phone": 1, "mac": 1, "web": 1}, spent
    new_mail = {
        who: mails_about(parity, title)[sent_before[who] :] for who, title in SERIES.items()
    }
    for who, sent in new_mail.items():
        assert [(m.method, m.sequence) for m in sent] == [("CANCEL", 1)], (who, sent)
        assert lines_starting(sent, "RECURRENCE-ID"), who
    assert new_mail["web"] == new_mail["phone"]
    assert new_mail["mac"] == new_mail["phone"]


#: Records an older server (or a hand edit) can leave on a series, around the one occurrence the
#: test then edits or deletes: a key before the series starts; a record that is not an object; a
#: record under a key spelled without its ``Z``.
STALE = {
    "20310224T090000Z": {"Subject": "before the series"},
    "garbage": "x",
    "20310324T090000": {"Subject": "spelled without Z"},
}


async def test_k11_k16_the_stored_map_each_front_end_writes_back_differs(
    parity: Meetings,
) -> None:
    """Which other stored records an occurrence edit keeps and the spelling of an old key: PINNED
    AS THEY ARE TODAY, the three differ.

    * iPhone: keeps every record verbatim, the damaged one too, and an old Z-less key is NOT
      re-spelled (``_canon_instance_id`` only knows the dotted forms).
    * Mac (EWS): keeps only object records inside the series' span, with every key re-spelled to
      the canonical form.
    * Web: keeps every object record (also one before the series), keys re-spelled; the
      damaged one is dropped.
    """
    ids = await three_series(parity)
    for title in SERIES.values():
        seed_exceptions(parity, title, dict(STALE))
    await parity.iphone.change(
        "Calendar",
        ids["phone"],
        occurrence_edit(SECOND_DOTTED, Subject="Edited"),
    )
    master = await mac_master(parity, SERIES["mac"])
    message = await mac_edit_occurrence(
        parity.world.mac,
        master,
        2,
        set_field("item:Subject", "<t:Subject>Edited</t:Subject>", element="CalendarItem"),
    )
    assert response_code(message) == "NoError"
    parity.web_edit(
        parity.mid(SERIES["web"]),
        {"title": "Edited", "scope": "this", "occurrence": SECOND},
        instance=SECOND,
    )
    phone, mac, web = (stored(parity, SERIES[who]) for who in ("phone", "mac", "web"))
    assert set(phone) == {"20310224T090000Z", "garbage", "20310324T090000", SECOND}, phone
    assert phone["garbage"] == "x"
    assert set(mac) == {"20310324T090000Z", SECOND}, mac
    assert set(web) == {"20310224T090000Z", "20310324T090000Z", SECOND}, web
    for found in (phone, mac, web):
        assert found[SECOND]["Subject"] == "Edited"


# --------------------------------------------------------------------------------------------
# A stored occurrence record that is not an object reads as absent, on every front-end
# --------------------------------------------------------------------------------------------


async def phone_statuses(parity: Meetings, commands: Element) -> list[tuple[str, str]]:
    """Send ``commands`` in a Calendar Sync as the iPhone does and return the Status the server
    gave the collection and each command it answered (``[("Collection", "1"), ...]``): the
    ScenarioError ``IPhone.change`` raises for a failed collection hides a per-command Status."""
    phone = parity.iphone
    collection_id = phone.folder_id("Calendar")
    request = sync_request(
        [SyncCollection(collection_id, phone._keys[collection_id], "Calendar", commands=commands)]
    )
    response = await phone.eas.send("Sync", request)
    assert response is not None
    phone._absorb(response)
    found: list[tuple[str, str]] = []
    holder = response.find("Collections")
    assert holder is not None
    for collection in holder.children:
        if collection.tag != "Collection":
            continue
        status = collection.find("Status")
        found.append(("Collection", status.text or "" if status is not None else ""))
        responses = collection.find("Responses")
        for answer in responses.children if responses is not None else []:
            status = answer.find("Status")
            found.append((answer.tag, status.text or "" if status is not None else ""))
    return found


def change_of(server_id: str, edit: OccurrenceEdit) -> Element:
    commands = Element("AirSync", "Commands")
    change = commands.add(Element("AirSync", "Change"))
    change.add(Element("AirSync", "ServerId", text=server_id))
    change.add(Element("AirSyncBase", "InstanceId", text=edit.instance_id))
    change.add(edit.data)
    return commands


def delete_of(server_id: str, instance_id: str) -> Element:
    commands = Element("AirSync", "Commands")
    delete = commands.add(Element("AirSync", "Delete"))
    delete.add(Element("AirSync", "ServerId", text=server_id))
    delete.add(Element("AirSyncBase", "InstanceId", text=instance_id))
    return commands


def methods(sent: list[Sent]) -> list[tuple[str, int]]:
    return [(m.method, m.sequence) for m in sent]


async def test_f16_an_iphone_edit_of_an_occurrence_with_a_damaged_record_is_an_edit_of_a_new_one(
    parity: Meetings,
) -> None:
    ids = await three_series(parity)
    seed_exceptions(parity, SERIES["phone"], {SECOND: "x"})
    sent_before = len(mails_about(parity, SERIES["phone"]))
    change = occurrence_edit(
        SECOND_DOTTED,
        Subject="Special Phone series",
        StartTime="20310310T100000Z",
        EndTime="20310310T110000Z",
    )
    statuses = await phone_statuses(parity, change_of(ids["phone"], change))
    assert all(status == "1" for _, status in statuses), statuses
    # the record is the edit alone, as on an occurrence nobody had touched ...
    assert stored(parity, SERIES["phone"]) == {
        SECOND: {
            "Subject": "Special Phone series",
            "StartTime": "20310310T100000Z",
            "EndTime": "20310310T110000Z",
        }
    }
    # ... and the guests are told as for one: a REQUEST for the occurrence, SEQUENCE 1
    told = mails_about(parity, SERIES["phone"])[sent_before:]
    assert methods(told) == [("REQUEST", 1)] and lines_starting(told, "RECURRENCE-ID")


async def test_f16_an_iphone_delete_of_an_occurrence_with_a_damaged_record_deletes_it(
    parity: Meetings,
) -> None:
    ids = await three_series(parity)
    seed_exceptions(parity, SERIES["phone"], {THIRD: "x"})
    sent_before = len(mails_about(parity, SERIES["phone"]))
    statuses = await phone_statuses(parity, delete_of(ids["phone"], THIRD_DOTTED))
    assert all(status == "1" for _, status in statuses), statuses
    assert stored(parity, SERIES["phone"]) == {THIRD: {"Deleted": True}}
    told = mails_about(parity, SERIES["phone"])[sent_before:]
    assert methods(told) == [("CANCEL", 1)] and lines_starting(told, "RECURRENCE-ID")


async def test_f16_the_mac_and_the_web_already_read_a_damaged_record_as_absent(
    parity: Meetings,
) -> None:
    """Pinned as they are: the same stored value, the same edit and the same delete from the Mac
    and from the web end as on an occurrence nobody touched (EWS and the web read the map through
    ``occurrences.load_exceptions``, which keeps only object records)."""
    await three_series(parity)
    for who in ("mac", "web"):
        seed_exceptions(parity, SERIES[who], {SECOND: "x", THIRD: "x"})
    master = await mac_master(parity, SERIES["mac"])
    message = await mac_edit_occurrence(
        parity.world.mac,
        master,
        2,
        set_field("item:Subject", "<t:Subject>Edited</t:Subject>", element="CalendarItem"),
    )
    assert response_code(message) == "NoError"
    message = await mac_delete_occurrence(
        parity.world.mac, master, 3, cancellations="SendOnlyToAll"
    )
    assert response_code(message) == "NoError"
    parity.web_edit(
        parity.mid(SERIES["web"]),
        {"title": "Edited", "scope": "this", "occurrence": SECOND},
        instance=SECOND,
    )
    parity.web_delete(parity.mid(SERIES["web"]), scope="this", instance=THIRD)
    for who in ("mac", "web"):
        assert stored(parity, SERIES[who]) == {
            SECOND: {"Subject": "Edited"},
            THIRD: {"Deleted": True},
        }, who
