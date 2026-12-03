"""b19-01: Ping Status 7 means "FolderSync has something to deliver" -- and nothing else.

The first iPhone sitting looked as if Ping answered Status 7 ("folder
hierarchy sync required", [MS-ASCMD] 2.2.1.13) after every ordinary item change, each time followed
by a FolderSync with ``Count 0``. The capture says otherwise (its ``ts`` is the moment a request
STARTED, and the phone leaves ~20 Pings held at once): every Status 7 was answered at the instant of
one of three real folder changes (a folder added, renamed, deleted on the server) and the FolderSync
right after it delivered an Add / Update / Update. The Count 0 FolderSyncs were the phone's own
refreshes, not an answer to a Ping.

These pin both halves of the contract for an iPhone that monitors every folder it syncs:

* an item changing -- mail in or out, read, flagged, moved, a draft, a SmartForward, calendar
  edits, contacts, reminders, notes -- never turns a Ping into Status 7 and never gives the next
  FolderSync anything to deliver;
* a folder added / renamed / deleted answers Status 7 once, the FolderSync after it delivers the
  change, and the next Ping is quiet (Status 1).
"""

from __future__ import annotations

from pyexchangeserver.eas.wbxml import Element
from scenarios.devices import World, draft, event, mac_update, meeting, note, reminder
from scenarios.devices import card as contact_card

FIRST_MONDAY = ("20260713T090000Z", "20260713T100000Z")


async def _ping(world: World) -> str:
    """One Ping over every collection the phone holds; returns its Status."""
    phone = world.iphone
    folders = [
        (phone.folder_id(name), kind)
        for name, kind in (
            ("Inbox", "Email"),
            ("Drafts", "Email"),
            ("Sent Items", "Email"),
            ("Calendar", "Calendar"),
            ("Contacts", "Contacts"),
            ("Tasks", "Tasks"),
            ("Notes", "Notes"),
        )
    ]
    response = await phone.eas.ping(*folders, heartbeat=1)
    status = response.find("Status")
    assert status is not None and status.text is not None
    return status.text


async def _hierarchy_delta(world: World) -> int:
    """How many Add/Update/Delete the phone's next FolderSync would be told (and take them)."""
    phone = world.iphone
    response = await phone.eas.folder_sync(phone._hierarchy_key)  # noqa: SLF001
    changes = response.find("Changes")
    assert changes is not None
    key = response.find("SyncKey")
    assert key is not None and key.text
    phone._hierarchy_key = key.text  # noqa: SLF001 - the phone's own stored FolderSync key
    return len([c for c in changes.children if c.tag in ("Add", "Update", "Delete")])


async def _prime_drafts_and_sent(world: World) -> None:
    for name in ("Drafts", "Sent Items"):
        await world.iphone.sync(name)


async def _assert_quiet_hierarchy(world: World, what: str) -> None:
    status = await _ping(world)
    assert status in ("1", "2"), f"Ping answered Status {status} after {what}"
    assert await _hierarchy_delta(world) == 0, f"FolderSync had folders to deliver after {what}"


async def test_b19_mail_in_read_flagged_moved_and_deleted_never_turn_a_ping_into_status_7(
    world: World,
) -> None:
    await _prime_drafts_and_sent(world)
    assert await _ping(world) in ("1", "2")

    await world.deliver_mail("Hello")
    await _assert_quiet_hierarchy(world, "mail arrived")

    (mail,) = await world.iphone.sync("Inbox")
    await world.iphone.set_read("Inbox", mail.server_id, True)
    await _assert_quiet_hierarchy(world, "the phone marked it read")

    item = await world.mac.item("inbox", "Hello")
    await world.mac.mark_read(item, False)
    await _assert_quiet_hierarchy(world, "the Mac marked it unread")

    await world.iphone.sync("Inbox")
    moved = await world.mac.move(item, "drafts")
    assert moved
    await _assert_quiet_hierarchy(world, "the Mac moved it to another folder")

    flagged = (await world.mac.items("drafts"))[0]
    flag = (
        '<t:SetItemField><t:FieldURI FieldURI="item:Flag"/><t:Message><t:Flag>'
        "<t:FlagStatus>Flagged</t:FlagStatus></t:Flag></t:Message></t:SetItemField>"
    )
    await mac_update(world.mac, flagged, flag)
    await _assert_quiet_hierarchy(world, "the Mac flagged it")

    await world.mac.delete((await world.mac.items("drafts"))[0], permanently=False)
    await _assert_quiet_hierarchy(world, "the Mac deleted it")


async def test_b19_drafts_and_smart_forward_never_turn_a_ping_into_status_7(world: World) -> None:
    await _prime_drafts_and_sent(world)
    await world.deliver_mail("To forward")
    (mail,) = await world.iphone.sync("Inbox")

    # A draft Add, then edits (iOS re-sends the snapshot): the capture's 22:44 and 22:53 events.
    draft_id = await world.iphone.add("Drafts", draft("Draft one", "first words"))
    await _assert_quiet_hierarchy(world, "a draft was added")
    await world.iphone.change("Drafts", draft_id, draft("Draft one", "first words, more"))
    await _assert_quiet_hierarchy(world, "a draft was edited")

    # SmartForward with the full MIME and SaveInSentItems: a new item in Sent Items.
    request = Element("ComposeMail", "SmartForward")
    request.add(Element("ComposeMail", "ClientId", text="fwd-1"))
    request.add(Element("ComposeMail", "SaveInSentItems"))
    source = request.add(Element("ComposeMail", "Source"))
    source.add(Element("ComposeMail", "FolderId", text=world.iphone.folder_id("Inbox")))
    source.add(Element("ComposeMail", "ItemId", text=mail.server_id))
    request.add(Element("ComposeMail", "ReplaceMime"))
    mime = (
        b"From: user-a@example.org\r\nTo: carol@remote.example\r\nSubject: Fwd: To forward\r\n"
        b"MIME-Version: 1.0\r\nContent-Type: text/plain\r\n\r\nSee below.\r\n"
    )
    request.add(Element("ComposeMail", "Mime", data=mime))
    assert await world.iphone.eas.send("SmartForward", request) is None
    await _assert_quiet_hierarchy(world, "a SmartForward filed a copy in Sent Items")
    sent = await world.iphone.sync("Sent Items")
    assert [i.subject for i in sent.added] == ["Fwd: To forward"]
    await _assert_quiet_hierarchy(world, "the phone downloaded the Sent copy")

    await world.iphone.delete("Drafts", draft_id)
    await _assert_quiet_hierarchy(world, "the draft was deleted")


async def test_b19_calendar_contact_task_and_note_edits_never_turn_a_ping_into_status_7(
    world: World,
) -> None:
    await _prime_drafts_and_sent(world)
    start, end = FIRST_MONDAY

    # Calendar: add, change, a one-occurrence edit and delete of a weekly series, a delete.
    one = await world.iphone.add("Calendar", event("Lunch", start, end, uid="b19-lunch"))
    await _assert_quiet_hierarchy(world, "an event was added")
    longer = event("Lunch", start, "20260713T103000Z", uid="b19-lunch")
    await world.iphone.change("Calendar", one, longer)
    await _assert_quiet_hierarchy(world, "an event was changed")
    series = await world.iphone.add(
        "Calendar", meeting("Standup", start, end, weekly=True, timezone=None)
    )
    await _assert_quiet_hierarchy(world, "a weekly series was added")
    await world.mac.create(
        "CalendarItem",
        "<t:Subject>Mac event</t:Subject><t:Start>2026-07-14T09:00:00Z</t:Start>"
        "<t:End>2026-07-14T10:00:00Z</t:End><t:IsAllDayEvent>false</t:IsAllDayEvent>",
    )
    await _assert_quiet_hierarchy(world, "the Mac created an event")
    await world.iphone.delete("Calendar", series)
    await _assert_quiet_hierarchy(world, "a series was deleted")

    # Contacts, Reminders, Notes.
    ann = contact_card({"FirstName": "Ann", "LastName": "Lee"})
    person = await world.iphone.add("Contacts", ann)
    await _assert_quiet_hierarchy(world, "a contact was added")
    anna = contact_card({"FirstName": "Anna", "LastName": "Lee"})
    await world.iphone.change("Contacts", person, anna)
    await _assert_quiet_hierarchy(world, "a contact was edited")
    task = await world.iphone.add("Tasks", reminder("Buy milk"))
    await _assert_quiet_hierarchy(world, "a reminder was added")
    await world.iphone.change("Tasks", task, reminder("Buy milk", importance="2"))
    await _assert_quiet_hierarchy(world, "a reminder was changed")
    await world.iphone.add("Notes", note("Plans", "one two"))
    await _assert_quiet_hierarchy(world, "a note was added")


async def test_b19_a_folder_added_renamed_or_deleted_answers_status_7_once(world: World) -> None:
    await _prime_drafts_and_sent(world)
    assert await _ping(world) in ("1", "2")

    # Added.
    folder_id = await world.mac.create_folder("Projects")
    assert await _ping(world) == "7"
    assert await _hierarchy_delta(world) == 1
    assert await _ping(world) in ("1", "2")
    assert await _ping(world) in ("1", "2")

    # Renamed.
    _success = await world.mac.ews.update_folder(folder_id, display_name="Projects 2027")
    assert _success
    assert await _ping(world) == "7"
    assert await _hierarchy_delta(world) == 1
    assert await _ping(world) in ("1", "2")

    # Deleted.
    await world.mac.ews.delete_folder(folder_id, delete_type="HardDelete")
    assert await _ping(world) == "7"
    assert await _hierarchy_delta(world) == 1
    assert await _ping(world) in ("1", "2")
    assert await _hierarchy_delta(world) == 0


async def test_b19_a_folder_outside_the_ipm_subtree_never_asks_for_a_folder_sync(
    world: World,
) -> None:
    """ActiveSync lists the IPM subtree only. A folder the Mac makes beside it (under the mailbox
    root) is a hierarchy change FolderSync can never deliver, so Ping must not ask for one: it
    would answer Status 7 for it every time, forever."""
    await _prime_drafts_and_sent(world)
    messages = await world.mac.ews.create_folder("root", "Beside the IPM root")
    assert messages[0].get("ResponseClass") == "Success"

    assert await _ping(world) in ("1", "2")
    assert await _hierarchy_delta(world) == 0
    assert await _ping(world) in ("1", "2")
