"""What a row of a mail list stands for, and so what is done to it: the conversation in the folder
where the list shows one row for each, a single message everywhere else (the results of a search,
Flagged, Drafts). The forms and links are read from the page and used as a browser uses them;
``mail.js`` puts the ticked rows into them (``test_mail_js.py``)."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from lxml import html as lxml_html

from pyexchangeserver.store import SpecialFolder, session_scope
from pyexchangeserver.web.apps.mail import actions, model

from .helpers import Mail, mids_in, mids_in_fid
from .test_actions import flag_status, post
from .test_threads import row_subjects, rows_of

BAR = '//div[contains(@class, "mail-selection")]'
MENU = '//ul[@id="mail-context-menu"]'
READER = '//div[contains(@class, "reader-actions")]'


def conversation(
    mail: Mail, name: str, *, hours: int = 1, role: SpecialFolder = SpecialFolder.INBOX
) -> list[int]:
    """Three messages of one conversation in one folder, oldest first."""
    first = f"<{name}1@t.invalid>"
    return [
        mail.deliver(
            subject=name if n == 1 else f"Re: {name}",
            text=f"{name} says {n}\n",
            message_id=f"<{name}{n}@t.invalid>",
            in_reply_to=first if n > 1 else None,
            references=first if n > 1 else None,
            age=timedelta(hours=hours, minutes=-n),
            role=role,
        )
        for n in (1, 2, 3)
    ]


async def page_at(harness, path: str):  # noqa: ANN001, ANN201
    response = await harness.client.get(path)
    assert response.status == 200, path
    return lxml_html.fromstring(await response.text())


async def fragment(harness, row):  # noqa: ANN001, ANN201
    """What a click on a row puts beside the list."""
    response = await harness.client.get(row.get("hx-get"), headers={"HX-Request": "true"})
    assert response.status == 200
    return lxml_html.fromstring(f"<div>{await response.text()}</div>")


def inputs(form) -> dict[str, str]:  # noqa: ANN001
    return {i.get("name"): i.get("value") for i in form.xpath(".//input")}


def fields(tree, where: str, action: str) -> dict[str, str]:  # noqa: ANN001
    """What the button of an action posts (the reader has some twice, in its menu too)."""
    first, *more = map(inputs, tree.xpath(f'{where}//form[@data-mail-action="{action}"]'))
    assert all(other == first for other in more)
    return first


def dialog(tree, where: str, name: str) -> dict[str, list[str]]:  # noqa: ANN001
    """The query of the link that opens a dialog (``move``, ``confirm/delete``)."""
    (address,) = set(tree.xpath(f'{where}//a[starts-with(@href, "/mail/{name}?")]/@href'))
    return parse_qs(urlsplit(address).query)


async def ids_of_select_all(harness, tree) -> list[int]:  # noqa: ANN001
    """What "Select All" ticks: the page's own question, asked as ``mail.js`` asks it."""
    (header,) = tree.xpath("//*[@data-select-params]")
    address = "/mail/mids?" + header.get("data-select-params")
    if header.get("data-threaded") == "1":
        address += "&conversation=1"
    text = await (await harness.client.get(address)).text()
    return [int(mid) for mid in text.split(",") if mid]


def mids_of(tree) -> list[int]:  # noqa: ANN001
    return [int(row.get("data-mid")) for row in rows_of(tree)]


# ---- Select All ----------------------------------------------------------------------------------


async def test_select_all_ticks_the_rows_the_list_shows(mail_web) -> None:
    harness, mail = mail_web
    for hours, name in enumerate(("Offers", "Newsletter", "Lease"), 1):
        conversation(mail, name, hours=hours)
    mail.deliver(subject="Alone", age=timedelta(minutes=1))
    mail.set_flag(mids_in(mail, SpecialFolder.INBOX)[0])
    conversation(mail, "Draft", role=SpecialFolder.DRAFTS)
    inbox, drafts = mail.fid(SpecialFolder.INBOX), mail.fid(SpecialFolder.DRAFTS)
    grouped = await page_at(harness, f"/mail/folder/{inbox}")
    assert row_subjects(grouped) == ["Alone", "Re: Offers", "Re: Newsletter", "Re: Lease"]
    assert await ids_of_select_all(harness, grouped) == mids_of(grouped)
    for path, rows in (
        (f"/mail/folder/{inbox}?q=Lease", 3),
        (f"/mail/folder/{inbox}?q=says&scope=all", 12),
        (f"/mail/folder/{drafts}", 3),
        ("/mail/folder/flagged", 1),
    ):
        single = await page_at(harness, path)
        assert len(mids_of(single)) == rows, path
        assert await ids_of_select_all(harness, single) == mids_of(single), path
    await post(harness, "/mail/prefs/threads", {"on": "0"})
    each = await page_at(harness, f"/mail/folder/{inbox}")
    assert len(mids_of(each)) == 10
    assert await ids_of_select_all(harness, each) == mids_of(each)


async def test_a_conversation_taken_out_of_select_all_is_not_deleted_with_the_rest(
    mail_web,
) -> None:
    """Select All gave every message of the folder. Taking the tick off a conversation's row took
    out its newest message; the older ones stayed selected, and the delete took all of it, from
    Trash for good."""
    harness, mail = mail_web
    trash = mail.fid(SpecialFolder.DELETED)
    for hours, name in enumerate(("Offers", "Newsletter"), 1):
        conversation(mail, name, hours=hours, role=SpecialFolder.DELETED)
    lease = conversation(mail, "Lease", hours=3, role=SpecialFolder.DELETED)
    tree = await page_at(harness, f"/mail/folder/{trash}")
    ticked = [mid for mid in await ids_of_select_all(harness, tree) if mid != lease[-1]]
    query = dialog(tree, BAR, "confirm/delete")
    assert query == {"folder": [str(trash)], "conversation": ["1"]}
    address = f"/mail/confirm/delete?folder={trash}&conversation=1&mids="
    card = await page_at(harness, address + ",".join(map(str, ticked)))
    (form,) = card.xpath('//form[contains(@class, "dialog-card")]')
    said = " ".join(form.text_content().split())
    assert "Delete these messages for good?" in said
    assert "“Re: Offers”, “Re: Newsletter”, “Offers” and 3 more" in said
    assert (await post(harness, form.get("action"), inputs(form), htmx=False)).status == 303
    assert mids_in(mail, SpecialFolder.DELETED) == lease


async def test_a_row_names_the_message_it_stood_for_before_a_new_one_came(mail_web) -> None:
    """What ``mail.js`` takes the row of a ticked conversation out of the selection by."""
    harness, mail = mail_web
    trip = conversation(mail, "Trip")
    alone = mail.deliver(subject="Alone", age=timedelta(minutes=1))
    inbox = f"/mail/folder/{mail.fid(SpecialFolder.INBOX)}"

    async def older(path: str) -> dict[int, str | None]:
        rows = rows_of(await page_at(harness, path))
        return {int(row.get("data-mid")): row.get("data-older") for row in rows}

    assert await older(inbox) == {alone: None, trip[2]: f"{trip[1]},{trip[0]}"}
    reply = mail.deliver(
        subject="Re: Trip",
        message_id="<Trip4@t.invalid>",
        in_reply_to="<Trip3@t.invalid>",
        references="<Trip1@t.invalid> <Trip3@t.invalid>",
        age=timedelta(0),
    )
    assert await older(inbox) == {reply: f"{trip[2]},{trip[1]},{trip[0]}", alone: None}
    assert set((await older(f"{inbox}?q=Trip")).values()) == {None}, "single messages"


async def test_the_older_messages_of_a_row_are_the_last_ones_by_date(
    mail_web, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row names some of them only, and a message that was moved has a new id: once webmail had
    moved a conversation (Archive, Undo) its newest message had the lowest id."""
    monkeypatch.setattr(model, "OLDER_MIDS", 1)
    harness, mail = mail_web
    trip, other = conversation(mail, "Trip"), conversation(mail, "Other", hours=2)
    whole = {"mids": str(trip[2]), "conversation": "1"}
    moved = await post(harness, "/mail/actions/archive", whole)
    undo = json.loads(moved.headers["HX-Trigger"])["mail-acted"]["undo"]
    assert (await post(harness, "/mail/actions/undo", {"undo": undo})).status == 204
    inbox = f"/mail/folder/{mail.fid(SpecialFolder.INBOX)}"
    ticked, _other = mids_of(await page_at(harness, inbox))
    assert ticked < max(set(mids_in(mail, SpecialFolder.INBOX)) - {*other}), "not the newest id"
    mail.deliver(
        subject="Re: Trip",
        message_id="<Trip4@t.invalid>",
        in_reply_to="<Trip3@t.invalid>",
        references="<Trip1@t.invalid> <Trip3@t.invalid>",
        age=timedelta(0),
    )
    rows = rows_of(await page_at(harness, inbox))
    assert [row.get("data-older") for row in rows] == [str(ticked), str(other[1])]


async def test_the_delete_card_takes_what_it_names_and_no_more(mail_web) -> None:
    """The card named one message and its button took the conversation (``conversation=1``)."""
    harness, mail = mail_web
    trash = mail.fid(SpecialFolder.DELETED)
    mids = conversation(mail, "Holiday", role=SpecialFolder.DELETED)
    whole = await page_at(
        harness, f"/mail/confirm/delete?folder={trash}&conversation=1&mids={mids[-1]}"
    )
    (form,) = whole.xpath('//form[contains(@class, "dialog-card")]')
    assert "“Re: Holiday”, “Holiday” and 1 more" in form.text_content()
    sent = inputs(form)
    assert sent["conversation"] == "0"
    assert sorted(map(int, sent["mids"].split(","))) == mids
    # a message that joins the conversation while the card is open is not on it
    late = mail.deliver(
        subject="Re: Holiday",
        message_id="<Holiday4@t.invalid>",
        in_reply_to="<Holiday1@t.invalid>",
        role=SpecialFolder.DELETED,
    )
    await post(harness, form.get("action"), sent, htmx=False)
    assert mids_in(mail, SpecialFolder.DELETED) == [late]


async def test_conversations_past_the_cap_are_left_whole(
    mail_web, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness, mail = mail_web
    first, second = conversation(mail, "Offers", hours=1), conversation(mail, "Lease", hours=2)
    monkeypatch.setattr(actions, "MAX_TARGETS", 5)
    with session_scope(harness.factory) as session:
        rows = [first[-1], second[-1]]
        taken = actions.target_items(session, mail.mailbox_id, rows, conversation=True)
        assert sorted(item.mid for item in taken) == first
        alone = actions.target_items(session, mail.mailbox_id, [*first, *second])
        assert [item.mid for item in alone] == [*first, *second][:5]
    monkeypatch.setattr(actions, "MAX_TARGETS", 2)
    with session_scope(harness.factory) as session:
        huge = actions.target_items(session, mail.mailbox_id, [first[-1]], conversation=True)
        assert len(huge) == 2, "a conversation of more than the cap goes in several turns"


# ---- lists of single messages --------------------------------------------------------------------


async def _single_lists(harness, mail: Mail) -> dict[str, tuple[str, list[int]]]:  # noqa: ANN001
    """A list of single messages of each kind: its address and its conversation's messages."""
    inbox, trash = mail.fid(SpecialFolder.INBOX), mail.fid(SpecialFolder.DELETED)
    roof = conversation(mail, "Roof")
    binned = conversation(mail, "Binned", role=SpecialFolder.DELETED)
    drafts = conversation(mail, "Draft", role=SpecialFolder.DRAFTS)
    for mid in roof:
        mail.set_flag(mid)
    return {
        "a search": (f"/mail/folder/{inbox}?q=Roof", roof),
        "a search in Trash": (f"/mail/folder/{trash}?q=Binned", binned),
        "Flagged": ("/mail/folder/flagged", roof),
        "Drafts": (f"/mail/folder/{mail.fid(SpecialFolder.DRAFTS)}", drafts),
    }


@pytest.mark.parametrize("name", ["a search", "a search in Trash", "Flagged", "Drafts"])
async def test_a_list_of_single_messages_says_so(mail_web, name: str) -> None:
    """The page took the "Organize by conversation" switch for the way the list is shown, so Trash
    on one result of a search, one draft or one flagged message took every message of its
    conversation in that folder."""
    harness, mail = mail_web
    path, mids = (await _single_lists(harness, mail))[name]
    tree = await page_at(harness, path)
    assert mids_of(tree) == mids[::-1]
    assert tree.xpath("//*[@data-select-params]/@data-threaded") == ["0"]
    for where in (BAR, MENU):
        assert fields(tree, where, "flag")["conversation"] == "0"
        assert dialog(tree, where, "move")["conversation"] == ["0"]
    switch = '//button[@role="menuitemcheckbox"]/@aria-checked'
    if "search" not in name:
        assert tree.xpath(switch) == ["true"], "the switch itself is still on"


async def test_trash_on_one_result_of_a_search_takes_that_message(mail_web) -> None:
    harness, mail = mail_web
    path, mids = (await _single_lists(harness, mail))["a search"]
    form = fields(await page_at(harness, path), MENU, "trash")
    done = await post(harness, "/mail/actions/trash", form | {"mids": str(mids[1])})
    assert done.status == 204
    assert mids_in(mail, SpecialFolder.INBOX) == [mids[0], mids[2]]


async def test_unflag_on_one_flagged_message_leaves_the_others_flagged(mail_web) -> None:
    harness, mail = mail_web
    path, mids = (await _single_lists(harness, mail))["Flagged"]
    form = fields(await page_at(harness, path), BAR, "unflag")
    await post(harness, "/mail/actions/unflag", form | {"mids": f"{mids[0]},{mids[2]}"})
    assert [flag_status(mail, mid) for mid in mids] == [None, "2", None]


async def test_move_from_a_search_takes_the_message_and_from_the_folder_the_conversation(
    mail_web,
) -> None:
    harness, mail = mail_web
    work = mail.new_folder("Work")
    path, mids = (await _single_lists(harness, mail))["a search"]

    async def move(list_path: str, mid: int) -> None:
        query = dialog(await page_at(harness, list_path), MENU, "move")
        address = "&".join(f"{key}={value}" for key, (value,) in query.items())
        shown = await page_at(harness, f"/mail/move?{address}&mids={mid}")
        (form,) = shown.xpath(f'//form[input[@name="to"][@value="{work}"]]')
        assert (await post(harness, "/mail/actions/move", inputs(form))).status == 204

    await move(path, mids[2])
    assert len(mids_in_fid(mail, work)) == 1 and mids_in(mail, SpecialFolder.INBOX) == mids[:2]
    await move(path.partition("?")[0], mids[1])
    assert len(mids_in_fid(mail, work)) == 3 and not mids_in(mail, SpecialFolder.INBOX)


# ---- the buttons over an open message ------------------------------------------------------------


async def _opened(harness, path: str, mid: int, how: str) -> Any:  # noqa: ANN001, ANN401
    """The page with message ``mid`` of the list at ``path`` open: by a click, or loaded so."""
    tree = await page_at(harness, path)
    (row,) = [r for r in rows_of(tree) if r.get("data-mid") == str(mid)]
    return await (page_at(harness, row.get("href")) if how == "load" else fragment(harness, row))


@pytest.mark.parametrize("how", ["click", "load"])
async def test_a_message_opened_from_a_list_of_single_messages_is_acted_on_alone(
    mail_web, how: str
) -> None:
    harness, mail = mail_web
    lists = await _single_lists(harness, mail)
    path, roof = lists["a search"]
    result = await _opened(harness, path, roof[1], how)
    assert len(result.xpath("//details[@data-mid]")) == 3, "the conversation is shown around it"
    assert result.xpath("//@data-mark-conversation") == ["0"], "and it alone is marked as read"
    assert dialog(result, READER, "move")["conversation"] == ["0"]
    await post(harness, "/mail/actions/trash", fields(result, READER, "trash"))
    assert mids_in(mail, SpecialFolder.INBOX) == [roof[0], roof[2]]
    path, drafts = lists["Drafts"]
    draft = await _opened(harness, path, drafts[1], how)
    form = fields(draft, READER, "trash")
    assert (form["mids"], form["conversation"]) == (str(drafts[1]), "0")
    await post(harness, "/mail/actions/trash", form)
    assert mids_in(mail, SpecialFolder.DRAFTS) == [drafts[0], drafts[2]]
    path, binned = lists["a search in Trash"]
    found = await _opened(harness, path, binned[2], how)
    query = dialog(found, READER, "confirm/delete")
    assert (query["conversation"], query["mids"]) == (["0"], [str(binned[2])])


@pytest.mark.parametrize("how", ["click", "load"])
async def test_a_message_opened_from_a_conversations_row_is_acted_on_with_its_conversation(
    mail_web, how: str
) -> None:
    harness, mail = mail_web
    lists = await _single_lists(harness, mail)
    path, roof = lists["a search"]
    reader = await _opened(harness, path.partition("?")[0], roof[2], how)
    assert len(reader.xpath("//details[@data-mid]")) == 3
    assert reader.xpath("//@data-mark-conversation") == ["1"]
    assert fields(reader, READER, "archive")["conversation"] == "1"
    assert dialog(reader, READER, "move")["conversation"] == ["1"]
    # Trash shows a message alone, but the row it was opened from counts three
    path, binned = lists["a search in Trash"]
    alone = await _opened(harness, path.partition("?")[0], binned[2], how)
    assert not alone.xpath("//details[@data-mid]")
    assert dialog(alone, READER, "confirm/delete")["conversation"] == ["1"]


# ---- a page of an older version, still open in a tab ---------------------------------------------


@pytest.mark.parametrize("threads", ["1", "0"])
async def test_a_dialog_that_is_not_told_goes_by_the_switch(mail_web, threads: str) -> None:
    """The addresses of 0.1.6 name the messages only. Its rows were conversations where the switch
    is on, and Move... from such a page took the newest message out of one."""
    harness, mail = mail_web
    await post(harness, "/mail/prefs/threads", {"on": threads})
    inbox, trash = mail.fid(SpecialFolder.INBOX), mail.fid(SpecialFolder.DELETED)
    roof = conversation(mail, "Roof")
    binned = conversation(mail, "Binned", role=SpecialFolder.DELETED)
    move = await page_at(harness, f"/mail/move?folder={inbox}&mids={roof[2]}")
    said = {inputs(form)["conversation"] for form in move.xpath('//form[input[@name="to"]]')}
    assert said == {threads}
    card = await page_at(harness, f"/mail/confirm/delete?folder={trash}&mids={binned[2]}")
    (form,) = card.xpath('//form[contains(@class, "dialog-card")]')
    named = sorted(map(int, inputs(form)["mids"].split(",")))
    assert named == (binned if threads == "1" else binned[2:])
