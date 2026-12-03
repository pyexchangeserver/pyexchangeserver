"""The web client beside the phone (EAS) and the Mac (EWS), one test per flow.

``Browser`` (``scenarios/devices.py``) is the web UI on the same store and notification bus as the
two protocol front ends. The flows:

1. a web edit wakes the phone's held Ping, and its next Sync carries the change;
2. a phone edit fires the web's ``/live`` stream, and the pane (its own refresh URL) shows it;
3. the same two with the Mac (a held ``GetStreamingEvents``; FindItem);
4. a meeting made on the web, answered from a second mailbox's phone, the answer on the web;
5. a mail sent from the web reaches the second mailbox's phone, its copy is in Sent on the Mac.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from xml.etree.ElementTree import tostring

import pytest

from pyexchangeserver.ews.soap import NS_T
from pyexchangeserver.store import SpecialFolder, session_scope, user_by_address
from pyexchangeserver.store.service import folder_by_role
from scenarios.devices import (
    SECOND_ADDRESS,
    Browser,
    EasItem,
    EwsItem,
    Pane,
    World,
    contact,
    eas_text,
    event,
    mac_watch,
    note,
    reminder,
)

DAY = "2026-07-20"
PHONE_START, PHONE_END = "20260720T090000Z", "20260720T100000Z"
#: What each app's page and live pane are called in the web UI.
PAGES = {
    "mail": ("/mail", "mail-list"),
    "event": (f"/calendar?view=week&date={DAY}", "cal-pane"),
    "contact": ("/contacts", "contacts-live"),
    "reminder": ("/reminders?list=all", "reminders-live"),
    "note": ("/notes", "notes-live"),
}


def _fid(world: World, role: SpecialFolder) -> int:
    """The ``fid`` of the world's account's folder with this role."""
    with session_scope(world.server.factory) as session:
        user = user_by_address(session, world.address)
        assert user is not None and user.mailbox is not None
        folder = folder_by_role(session, user.mailbox.id, role)
        assert folder is not None
        return folder.fid


def _web_event_form(world: World, title: str, **more: str) -> dict[str, str]:
    """The editor's fields as the page posts them: a one-hour event on :data:`DAY`."""
    return {
        "title": title,
        "location": "",
        "calendar": str(_fid(world, SpecialFolder.CALENDAR)),
        "start_date": DAY,
        "start_time": "09:00",
        "end_date": DAY,
        "end_time": "10:00",
        "zone": "Europe/London",
        "repeat": "never",
        "alert": "none",
        "busy": "2",
        "notes": "",
        "scope": "all",
        "view": "week",
        "date": DAY,
        "change_number": "0",
        "occ": "",
        **more,
    }


def _number_in(pattern: str, text: str) -> int:
    found = re.search(pattern, text)
    assert found is not None, f"{pattern!r} not in {text!r}"
    return int(found.group(1))


def _web(world: World, address: str | None = None) -> Browser:
    browser = world.browser if address is None else world.other_browsers[address]
    assert browser is not None, "start the world with web=True"
    return browser


def _live_fast(world: World) -> None:
    """The live stream's own pacing, shortened so the tests do not wait out its 3 s throttle."""
    from pyexchangeserver.web.core.app import LIVE_KEY

    assert world.server.web_app is not None
    world.server.web_app[LIVE_KEY].throttle = 0.3


# --------------------------------------------------------------------------------------------
# The web edits, by kind: what the person does in the page
# --------------------------------------------------------------------------------------------


async def _created_note_mid(browser: Browser) -> int:
    made = await browser.post("/notes/new", {"folder": "all"})
    assert made.status == 303, await made.text()
    return _number_in(r"/notes/n/(\d+)", made.headers["Location"])


async def _web_creates_a_note(world: World) -> None:
    browser = _web(world)
    mid = await _created_note_mid(browser)
    editor = await (await browser.get(f"/notes/n/{mid}")).text()
    cn = re.search(r'id="note-cn"[^>]*value="(\d+)"', editor) or re.search(
        r'value="(\d+)"[^>]*id="note-cn"', editor
    )
    assert cn is not None
    saved = await browser.post(
        f"/notes/n/{mid}",
        {"cn": cn.group(1), "html": "<div>Weekend plan</div><div>buy <b>bread</b></div>"},
    )
    assert saved.status == 200, await saved.text()


async def _web_creates_a_contact(world: World) -> None:
    made = await _web(world).post(
        "/contacts/new",
        {
            "first": "Ada",
            "last": "Lovelace",
            "email_slot": "EmailAddress1",
            "email_value": "ada@x.example",
            "cn": "0",
        },
        htmx=True,
    )
    assert made.status == 200, await made.text()


async def _web_creates_a_reminder(world: World) -> None:
    made = await _web(world).post("/reminders/new", {"title": "Eggs", "list": "all"}, htmx=True)
    assert made.status == 204, await made.text()


async def _web_creates_an_event(world: World) -> None:
    made = await _web(world).post("/calendar/event/new", _web_event_form(world, "Dentist"))
    assert made.status == 303, await made.text()


# --------------------------------------------------------------------------------------------
# Flow 1: web edit -> the phone's Ping wakes, its Sync carries it
# --------------------------------------------------------------------------------------------


@dataclass
class PhoneCase:
    """One web edit and what the phone must then hold. ``watch`` is the phone folder it pings."""

    watch: str
    web_edit: Callable[[World, EasItem | None], Awaitable[None]]
    verify: Callable[[World, EasItem | None], Awaitable[None]]
    #: Mail the web edits is delivered first and synced to the phone (``None``: nothing to start).
    start_with_mail: bool = False


def _mail_mid(item: EasItem | None) -> str:
    assert item is not None
    return item.server_id  # an EAS ServerId is the item's mid, which is what the web's pages use


async def _web_marks_read(world: World, item: EasItem | None) -> None:
    done = await _web(world).post("/mail/actions/read", {"mids": _mail_mid(item)}, htmx=True)
    assert done.status == 204, await done.text()


async def _phone_sees_read(world: World, item: EasItem | None) -> None:
    (changed,) = (await world.iphone.sync("Inbox")).changed
    assert item is not None
    assert changed.server_id == item.server_id and changed.get("Read") == "1"


async def _web_flags(world: World, item: EasItem | None) -> None:
    done = await _web(world).post("/mail/actions/flag", {"mids": _mail_mid(item)}, htmx=True)
    assert done.status == 204, await done.text()


async def _phone_sees_flag(world: World, item: EasItem | None) -> None:
    (changed,) = (await world.iphone.sync("Inbox")).changed
    assert eas_text(changed, "Flag", "Status") == "2"


async def _web_trashes(world: World, item: EasItem | None) -> None:
    done = await _web(world).post("/mail/actions/trash", {"mids": _mail_mid(item)}, htmx=True)
    assert done.status == 204, await done.text()


async def _phone_sees_it_gone(world: World, item: EasItem | None) -> None:
    assert item is not None
    assert (await world.iphone.sync("Inbox")).deleted == [item.server_id]
    (moved,) = await world.iphone.sync("Deleted Items")
    assert moved.subject == "Hello"


def _phone_gets(folder: str, field_name: str, value: str) -> Callable[..., Awaitable[None]]:
    async def verify(world: World, _item: EasItem | None) -> None:
        (added,) = await world.iphone.sync(folder)
        assert added.get(field_name) == value, added.fields

    return verify


async def _noop_start(_world: World, _item: EasItem | None) -> None:
    return None


PHONE_CASES = {
    "mail-read": PhoneCase("Inbox", _web_marks_read, _phone_sees_read, start_with_mail=True),
    "mail-flag": PhoneCase("Inbox", _web_flags, _phone_sees_flag, start_with_mail=True),
    "mail-trash": PhoneCase("Inbox", _web_trashes, _phone_sees_it_gone, start_with_mail=True),
    "event": PhoneCase(
        "Calendar",
        lambda w, _i: _web_creates_an_event(w),
        _phone_gets("Calendar", "Subject", "Dentist"),
    ),
    "contact": PhoneCase(
        "Contacts",
        lambda w, _i: _web_creates_a_contact(w),
        _phone_gets("Contacts", "LastName", "Lovelace"),
    ),
    "reminder": PhoneCase(
        "Tasks",
        lambda w, _i: _web_creates_a_reminder(w),
        _phone_gets("Tasks", "Subject", "Eggs"),
    ),
    "note": PhoneCase(
        "Notes",
        lambda w, _i: _web_creates_a_note(w),
        _phone_gets("Notes", "Subject", "Weekend plan"),
    ),
}


@pytest.mark.parametrize("kind", sorted(PHONE_CASES))
async def test_web1_a_web_edit_wakes_the_phones_ping_and_its_sync_carries_it(
    web_world: World, kind: str
) -> None:
    case = PHONE_CASES[kind]
    held: EasItem | None = None
    if case.start_with_mail:
        await web_world.deliver_mail("Hello")
        (held,) = await web_world.iphone.sync("Inbox")
    ping = web_world.iphone.hold_ping(case.watch)
    await asyncio.sleep(0.3)
    assert not ping.done(), "nothing changed yet: the Ping is still held"

    await case.web_edit(web_world, held)

    answer = await asyncio.wait_for(ping, timeout=5)
    status = answer.find("Status")
    assert status is not None and status.text == "2", "Status 2: a monitored folder has changes"
    await case.verify(web_world, held)


# --------------------------------------------------------------------------------------------
# Flow 2: phone edit -> the web's /live stream fires, the pane shows it
# --------------------------------------------------------------------------------------------


async def _phone_marks_read(world: World) -> None:
    (mail,) = world.iphone.view("Inbox")
    await world.iphone.set_read("Inbox", mail.server_id, True)


async def _phone_adds_an_event(world: World) -> None:
    await world.iphone.add("Calendar", event("Dentist", PHONE_START, PHONE_END, uid="web1-dentist"))


async def _phone_adds_a_contact(world: World) -> None:
    await world.iphone.add("Contacts", contact("Ada", "Lovelace", "ada@x.example"))


async def _phone_adds_a_reminder(world: World) -> None:
    await world.iphone.add("Tasks", reminder("Eggs"))


async def _phone_adds_a_note(world: World) -> None:
    await world.iphone.add("Notes", note("Weekend plan", "Weekend plan\nbuy bread"))


def _mail_row_is_read(pane: Pane) -> bool:
    (row,) = pane.tree.xpath("//a[@data-mid][@data-unread]")
    return row.get("data-unread") == "0"


PHONE_EDITS: dict[str, tuple[Callable[[World], Awaitable[None]], Callable[[Pane], bool]]] = {
    "mail": (_phone_marks_read, _mail_row_is_read),
    "event": (_phone_adds_an_event, lambda pane: "Dentist" in pane.text),
    "contact": (_phone_adds_a_contact, lambda pane: "Lovelace" in pane.text),
    "reminder": (_phone_adds_a_reminder, lambda pane: "Eggs" in pane.text),
    "note": (_phone_adds_a_note, lambda pane: "Weekend plan" in pane.text),
}


@pytest.mark.parametrize("kind", sorted(PHONE_EDITS))
async def test_web1_a_phone_edit_fires_the_web_live_stream_and_the_pane_shows_it(
    web_world: World, kind: str
) -> None:
    _live_fast(web_world)
    browser = _web(web_world)
    if kind == "mail":
        await web_world.deliver_mail("Hello")
        await web_world.iphone.sync("Inbox")
    path, pane_id = PAGES[kind]
    pane = await browser.pane(path, pane_id)
    assert "since=" in pane.refresh_url, "the pane's own URL carries the watermark it shows"
    assert await browser.refresh(pane) is None, "nothing changed: the pane answers 204"
    tab = await browser.open_live()
    try:
        edit, shows = PHONE_EDITS[kind]
        await edit(web_world)
        assert await tab.changed() > tab.watermark
        refreshed = await browser.refresh(pane)
    finally:
        tab.close()
    assert refreshed is not None, "the pane re-rendered (200)"
    assert shows(refreshed)
    assert refreshed.watermark > pane.watermark
    assert await browser.refresh(refreshed) is None, "and is quiet again at its new watermark"


# --------------------------------------------------------------------------------------------
# Flow 3: the same two with the Mac
# --------------------------------------------------------------------------------------------


def _text_of(item: EwsItem) -> str:
    return "".join(item.node.itertext())


async def _mac_sees_read(world: World) -> None:
    (mail,) = await world.mac.items("inbox")
    assert mail.is_read


async def _mac_sees_flag(world: World) -> None:
    (mail,) = await world.mac.items("inbox")
    status = mail.node.find(f"{{{NS_T}}}Flag/{{{NS_T}}}FlagStatus")
    assert status is not None and status.text == "Flagged", tostring(mail.node)[:400]


async def _mac_sees_it_gone(world: World) -> None:
    assert await world.mac.items("inbox") == []
    (moved,) = await world.mac.items("deleteditems")
    assert moved.subject == "Hello"


def _mac_gets(folder: str, text: str) -> Callable[[World], Awaitable[None]]:
    async def verify(world: World) -> None:
        found = [i for i in await world.mac.items(folder) if text in _text_of(i)]
        assert len(found) == 1, f"{folder}: {[i.subject for i in await world.mac.items(folder)]}"

    return verify


MAC_CASES: dict[
    str,
    tuple[
        Callable[[World, EasItem | None], Awaitable[None]],
        Callable[[World], Awaitable[None]],
    ],
] = {
    "mail-read": (_web_marks_read, _mac_sees_read),
    "mail-flag": (_web_flags, _mac_sees_flag),
    "mail-trash": (_web_trashes, _mac_sees_it_gone),
    "event": (lambda w, _i: _web_creates_an_event(w), _mac_gets("calendar", "Dentist")),
    "contact": (lambda w, _i: _web_creates_a_contact(w), _mac_gets("contacts", "Lovelace")),
    "reminder": (lambda w, _i: _web_creates_a_reminder(w), _mac_gets("tasks", "Eggs")),
    "note": (lambda w, _i: _web_creates_a_note(w), _mac_gets("notes", "Weekend plan")),
}


@pytest.mark.parametrize("kind", sorted(MAC_CASES))
async def test_web1_a_web_edit_wakes_the_macs_stream_and_its_find_item_carries_it(
    web_world: World, kind: str
) -> None:
    web_edit, verify = MAC_CASES[kind]
    held: EasItem | None = None
    if kind.startswith("mail"):
        await web_world.deliver_mail("Hello")
        (held,) = await web_world.iphone.sync("Inbox")  # the mid the web's list shows
    watch = await mac_watch(web_world.mac)
    try:
        await asyncio.sleep(0.3)
        assert not watch.arrived.is_set()
        await web_edit(web_world, held)
        assert await watch.woken(), "the Mac's GetStreamingEvents carried an event"
    finally:
        watch.close()
    await verify(web_world)


async def _mac_marks_read(world: World) -> None:
    (mail,) = await world.mac.items("inbox")
    await world.mac.mark_read(mail, True)


async def _mac_adds_an_event(world: World) -> None:
    await world.mac.create(
        "CalendarItem",
        "<t:Subject>Dentist</t:Subject><t:Start>2026-07-20T09:00:00Z</t:Start>"
        "<t:End>2026-07-20T10:00:00Z</t:End><t:IsAllDayEvent>false</t:IsAllDayEvent>",
    )


async def _mac_adds_a_contact(world: World) -> None:
    await world.mac.create(
        "Contact", "<t:GivenName>Ada</t:GivenName><t:Surname>Lovelace</t:Surname>"
    )


async def _mac_adds_a_reminder(world: World) -> None:
    await world.mac.create("Task", "<t:Subject>Eggs</t:Subject>")


async def _mac_adds_a_note(world: World) -> None:
    await world.mac.create(
        "Item",
        "<t:ItemClass>IPM.StickyNote</t:ItemClass><t:Subject>Weekend plan</t:Subject>"
        '<t:Body BodyType="HTML">&lt;html&gt;&lt;body&gt;&lt;div&gt;Weekend plan&lt;/div&gt;'
        "&lt;div&gt;buy bread&lt;/div&gt;&lt;/body&gt;&lt;/html&gt;</t:Body>",
    )


MAC_EDITS: dict[str, Callable[[World], Awaitable[None]]] = {
    "mail": _mac_marks_read,
    "event": _mac_adds_an_event,
    "contact": _mac_adds_a_contact,
    "reminder": _mac_adds_a_reminder,
    "note": _mac_adds_a_note,
}


@pytest.mark.parametrize("kind", sorted(MAC_EDITS))
async def test_web1_a_mac_edit_fires_the_web_live_stream_and_the_pane_shows_it(
    web_world: World, kind: str
) -> None:
    _live_fast(web_world)
    browser = _web(web_world)
    if kind == "mail":
        await web_world.deliver_mail("Hello")
    path, pane_id = PAGES[kind]
    pane = await browser.pane(path, pane_id)
    tab = await browser.open_live()
    try:
        await MAC_EDITS[kind](web_world)
        assert await tab.changed() > tab.watermark
        refreshed = await browser.refresh(pane)
    finally:
        tab.close()
    assert refreshed is not None, "the pane re-rendered (200)"
    shows = PHONE_EDITS[kind][1]
    assert shows(refreshed)


# --------------------------------------------------------------------------------------------
# Flow 4: a meeting made on the web, answered from the second mailbox's phone
# --------------------------------------------------------------------------------------------


async def test_web1_a_meeting_made_on_the_web_is_answered_on_the_second_phone_and_shows_on_the_web(
    web_world_ab: World,
) -> None:
    world = web_world_ab
    _live_fast(world)
    web = _web(world)
    pyx_b_phone = world.other_phones[SECOND_ADDRESS]

    made = await web.post(
        "/calendar/event/new",
        _web_event_form(world, "Planning", invitee_add=SECOND_ADDRESS, send_update="1"),
    )
    assert made.status == 303, await made.text()
    mid = _number_in(r"event=(\d+)", made.headers["Location"])

    # user-b's phone gets the request and the tentative copy
    (request,) = await pyx_b_phone.sync("Inbox")
    assert request.subject == "Planning"
    (copy,) = await pyx_b_phone.sync("Calendar")
    assert copy.subject == "Planning"

    detail = await web.get(f"/calendar/event/{mid}")
    before = await detail.text()
    assert SECOND_ADDRESS.split("@")[0].title() in before or SECOND_ADDRESS in before
    assert "Accepted" not in before

    tab = await web.open_live()
    try:
        result = await pyx_b_phone.respond(request.server_id, 1)  # Accept
        assert result["Status"] == "1"
        assert await tab.changed() > tab.watermark
    finally:
        tab.close()

    after = await (await web.get(f"/calendar/event/{mid}")).text()
    assert re.search(r"Accepted", after), "the organizer sees the answer on the web"
    assert world.inbox(world.address) != [], "the reply also reached the organizer's mailbox"


# --------------------------------------------------------------------------------------------
# Flow 5: a mail sent from the web
# --------------------------------------------------------------------------------------------


async def test_web1_a_mail_sent_from_the_web_reaches_the_second_phone_and_the_sent_copy_the_mac(
    web_world_ab: World,
) -> None:
    world = web_world_ab
    pyx_b_phone = world.other_phones[SECOND_ADDRESS]
    ping = pyx_b_phone.hold_ping("Inbox")
    await asyncio.sleep(0.3)

    sent = await _web(world).post(
        "/mail/compose/send",
        [
            ("compose_id", "0123456789abcdef0123456789abcdef"),
            ("from", ""),
            ("to", SECOND_ADDRESS),
            ("subject", "Lunch on Friday"),
            ("body", "<p>Shall we? <i>Noon</i></p>"),
        ],
        htmx=True,
    )
    assert sent.status == 200 and (await sent.json())["sent"], await sent.text()

    answer = await asyncio.wait_for(ping, timeout=5)
    status = answer.find("Status")
    assert status is not None and status.text == "2", "the second phone's Ping woke"
    (arrived,) = await pyx_b_phone.sync("Inbox")
    assert arrived.subject == "Lunch on Friday"
    assert eas_text(arrived, "Body", "Data") is not None or arrived.get("Body") is not None

    (copy,) = await world.mac.items("sentitems")
    assert copy.subject == "Lunch on Friday"
    assert [m for m in await world.mac.items("drafts") if m.subject == "Lunch on Friday"] == [], (
        "sending consumed the draft"
    )
    # the other mailbox's Mac sees the same message in its Inbox
    (in_inbox,) = await world.others[SECOND_ADDRESS].items("inbox")
    assert in_inbox.subject == "Lunch on Friday"
