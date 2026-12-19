"""Notes pages and gestures (handler tests): folders, list, editor, autosave, move, delete."""

from __future__ import annotations

from sqlalchemy import select

from pyexchangeserver.store import Folder, SpecialFolder, session_scope
from pyexchangeserver.web.apps.notes import model as m
from pyexchangeserver.web.dev.notes import MEETING, WEEKEND

from ..harness import ORIGIN, WebFactory, WebHarness
from ..helpers import (
    assert_clean_markup,
    assert_cross_mailbox_404,
    assert_live_panes_ask_with_since,
    parse,
)
from .web_helpers import box_of, browser_of


def _mac_note(harness: WebHarness, subject: str, body: str, fid: int = 0) -> int:
    item = box_of(harness).write(m.add_note, fid, subject=subject, body=body, native=2)
    return item.mid


def _iphone_note(harness: WebHarness, subject: str, body: str, fid: int = 0) -> int:
    item = box_of(harness).write(m.add_note, fid, subject=subject, body=body, native=1)
    return item.mid


async def test_the_page_is_three_panes_with_folders_rows_and_an_empty_editor(
    make_web: WebFactory,
) -> None:
    harness = await make_web()
    box = box_of(harness)
    recipes = box.write(m.create_notes_folder, "Recipes")
    one = _mac_note(harness, "Weekend plan", WEEKEND)
    two = _iphone_note(harness, "Shopping", "Shopping\nMilk\nEggs", recipes.fid)
    text = await (await harness.client.get("/notes")).text()
    assert_clean_markup(text)
    tree = parse(text)
    assert [e.get("id") for e in tree.xpath('//div[@class="panes"]/*')] == [
        "pane-sidebar",
        "pane-list",
        "pane-detail",
    ]
    side = tree.xpath('//nav[@id="pane-sidebar"]')[0].text_content()
    assert "All Notes" in side and "Notes" in side and "Recipes" in side and "New Folder" in side
    rows = tree.xpath('//a[contains(@class,"note-row")]')
    assert {r.get("data-mid") for r in rows} == {str(one), str(two)}
    shopping = tree.xpath(f'//a[@data-mid="{two}"]')[0]
    assert shopping.xpath('.//div[@class="note-title"]')[0].text == "Shopping"
    assert "Milk Eggs" in shopping.xpath('.//span[@class="note-snippet"]')[0].text
    assert "Recipes" in shopping.xpath('.//div[@class="note-folder"]')[0].text_content()
    assert "No Note Selected" in tree.xpath('//section[@id="pane-detail"]')[0].text_content()
    assert tree.xpath('//a[@href="/settings#regional"]')
    # On a phone the empty detail pane is hidden. Notes must also be creatable from the list.
    assert tree.xpath('//section[@id="pane-list"]//form[@action="/notes/new"]//button')
    assert tree.xpath('//section[@id="pane-list"]//a[@href="#pane-sidebar"]')
    assert "notes.js" in text and "notes.css" in text
    only = parse(await (await harness.client.get(f"/notes?folder={recipes.fid}")).text())
    search = only.xpath('//form[@role="search"][@action="/notes"]')[0]
    assert search.get("hx-target") == "#notes-live"
    assert search.xpath('.//input[@name="folder"]/@value') == [str(recipes.fid)]
    assert [r.get("data-mid") for r in only.xpath('//a[contains(@class,"note-row")]')] == [str(two)]
    odd = parse(await (await harness.client.get("/notes?folder=junk")).text())
    assert len(odd.xpath('//a[contains(@class,"note-row")]')) == 2  # junk reads as All Notes


async def test_a_note_opens_in_the_editor_with_the_toolbar_and_the_note_cleaned(
    make_web: WebFactory,
) -> None:
    harness = await make_web()
    hostile = (
        "<html><body><div><h1>Plan</h1></div>"
        '<div onclick="x()">hi <b>there</b><script>alert(1)</script></div>'
        '<a href="javascript:alert(1)">bad</a></body></html>'
    )
    mid = _mac_note(harness, "Plan", hostile)
    browser = await browser_of(harness)
    page = await browser.get(f"/notes/n/{mid}")
    text = await page.text()
    assert_clean_markup(text)
    tree = parse(text)
    assert tree.xpath(f'//a[@data-mid="{mid}"][@aria-current="true"]')
    editor = tree.xpath('//div[@id="note-editor"]')[0]
    assert editor.xpath(".//h1")[0].text == "Plan"
    html = text.split('id="note-editor"', 1)[1]
    assert "onclick" not in html and "javascript:" not in html and "<script" not in html
    form = tree.xpath('//form[@id="note-form"]')[0]
    assert form.get("data-save-url") == f"/notes/n/{mid}"
    assert form.get("data-purify", "").endswith("purify-3.4.17.min.js")
    assert form.get("data-squire", "").endswith("squire-2.4.9.js")
    assert tree.xpath('//input[@id="note-cn"]')[0].get("value")
    toolbar = tree.xpath('//div[@role="toolbar"]')[0]
    disabled = {b.get("aria-label"): b.get("title") for b in toolbar.xpath(".//button[@disabled]")}
    assert disabled == {
        "Checklist": "Exchange notes cannot hold checklists",
        "Table": "Exchange notes cannot hold tables",
    }
    menu = toolbar.xpath('.//details[contains(@class,"format-menu")]')[0]
    assert [b.get("data-format") for b in menu.xpath(".//button[@data-format]")] == [
        "bold",
        "italic",
        "underline",
        "strikethrough",
    ]
    assert [i.get("data-block") for i in menu.xpath(".//button[@data-block]")] == [
        "h1",
        "h2",
        "h3",
        "div",
        "pre",
    ]
    assert [i.get("data-list") for i in menu.xpath(".//button[@data-list]")] == ["ul", "dash", "ol"]
    assert toolbar.xpath('.//button[@aria-label="Delete Note"]')
    assert toolbar.xpath('.//button[@aria-label="New Note"]')
    assert toolbar.xpath('.//button[@data-format="bold"][not(ancestor::details)]')
    assert toolbar.xpath('.//a[@href="/notes"]')
    assert form.xpath('.//button[@data-note-save][@aria-keyshortcuts="Control+S Meta+S"]')
    fragment = await browser.get(f"/notes/n/{mid}", htmx=True)
    assert "<html" not in await fragment.text()


async def test_an_iphone_note_opens_as_lines_and_is_not_changed_by_opening(
    make_web: WebFactory,
) -> None:
    harness = await make_web()
    mid = _iphone_note(harness, "Groceries", "Groceries\nMilk <2%>\n\nEggs")
    browser = await browser_of(harness)
    tree = parse(await (await browser.get(f"/notes/n/{mid}")).text())
    editor = tree.xpath('//div[@id="note-editor"]')[0]
    assert [d.text_content() for d in editor.xpath("./div")] == [
        "Groceries",
        "Milk <2%>",
        "",
        "Eggs",
    ]
    note = box_of(harness).read(m.get_note, mid)
    assert note is not None and note.is_plain
    # still the iPhone's plain note: nothing was written when it was opened
    stored = box_of(harness).read(m._note_item, mid)
    assert stored is not None and stored.native_body_type == 1


async def test_search_answers_a_fragment_and_a_live_refresh_a_204_when_nothing_changed(
    make_web: WebFactory,
) -> None:
    harness = await make_web()
    _mac_note(harness, "Weekend plan", WEEKEND)
    _iphone_note(harness, "Shopping", "Shopping\nMilk and eggs")
    browser = await browser_of(harness)
    found = await browser.get("/notes/list?q=eggs", htmx=True)
    text = await found.text()
    assert found.status == 200 and "Shopping" in text and "Weekend" not in text
    assert 'hx-swap-oob="innerHTML:#pane-sidebar"' in text
    assert_live_panes_ask_with_since(text)
    watermark = parse(text).xpath("//*[@data-live-pane]")[0].get("data-watermark")
    assert (await browser.get(f"/notes/list?since={watermark}", htmx=True)).status == 204
    _mac_note(harness, "Later", "<html><body>Later</body></html>")
    changed = await browser.get(f"/notes/list?since={watermark}", htmx=True)
    assert changed.status == 200 and "Later" in await changed.text()
    assert "No Results" in await (await browser.get("/notes/list?q=zzzz", htmx=True)).text()


async def test_the_compose_button_makes_a_note_in_the_open_folder(make_web: WebFactory) -> None:
    harness = await make_web()
    recipes = box_of(harness).write(m.create_notes_folder, "Recipes")
    browser = await browser_of(harness)
    made = await browser.post("/notes/new", {"folder": str(recipes.fid)}, htmx=True)
    assert made.status == 200
    assert made.headers["HX-Trigger"] == "notes-changed"
    mid = int(made.headers["HX-Push-Url"].split("/")[3].split("?")[0])
    form = parse(await made.text()).xpath('//form[@id="note-form"]')[0]
    assert form.get("data-new") == "1" and form.get("data-mid") == str(mid)
    note = box_of(harness).read(m.get_note, mid)
    assert note is not None and note.fid == recipes.fid
    plain = await browser.post("/notes/new", {"folder": "all"})
    assert plain.status == 303 and plain.headers["Location"].startswith("/notes/n/")
    assert (await browser.post("/notes/new", {"folder": "999999"})).status == 404


async def _save(browser, mid: int, cn: str, html: str):  # noqa: ANN001, ANN202
    response = await browser.post(f"/notes/n/{mid}", {"cn": cn, "html": html})
    return response, await response.json()


async def test_autosave_writes_the_note_sets_the_subject_and_refuses_a_stale_editor(
    make_web: WebFactory,
) -> None:
    harness = await make_web()
    mid = _iphone_note(harness, "Old title", "Old title\nbody")
    browser = await browser_of(harness)
    cn = (
        parse(await (await browser.get(f"/notes/n/{mid}")).text())
        .xpath('//input[@id="note-cn"]')[0]
        .get("value")
    )
    response, data = await _save(browser, mid, cn, "<h1>New title</h1><div>and <b>more</b></div>")
    assert response.status == 200
    assert (
        data["title"] == "New title"
        and int(data["cn"]) > int(cn)
        and data["watermark"] >= data["cn"]
    )
    note = box_of(harness).read(m.get_note, mid)
    assert note is not None and not note.is_plain and note.title == "New title"
    # the editor that still holds the old change number is told the note changed
    stale, body = await _save(browser, mid, cn, "<div>late</div>")
    assert stale.status == 409 and body == {"problem": "conflict"}
    after = box_of(harness).read(m.get_note, mid)
    assert after is not None and "late" not in after.html
    gone, body = await _save(browser, 10**9, "1", "<div>x</div>")
    assert gone.status == 404 and body["problem"] == "missing"
    huge, body = await _save(browser, mid, str(data["cn"]), "<div>" + "x" * (m.HTML_LIMIT + 1))
    assert huge.status == 422 and body["problem"] == "too-long"


async def test_the_editor_live_refresh_is_a_204_while_the_note_is_the_version_it_holds(
    make_web: WebFactory,
) -> None:
    harness = await make_web()
    mid = _mac_note(harness, "Plan", WEEKEND)
    browser = await browser_of(harness)
    page = parse(await (await browser.get(f"/notes/n/{mid}")).text())
    cn = page.xpath('//input[@id="note-cn"]')[0].get("value")
    pane = page.xpath('//div[@id="note-live"]')[0]
    assert pane.get("hx-include") == "#note-cn" and pane.get("data-live-pane") is not None
    assert_live_panes_ask_with_since(page)
    same = await browser.get(f"/notes/n/{mid}?since=1&cn={cn}", htmx=True)
    assert same.status == 204
    stale = await browser.get(f"/notes/n/{mid}?since=1&cn=1", htmx=True)
    assert stale.status == 200 and 'id="note-live"' in await stale.text()
    reload = await browser.get(f"/notes/n/{mid}?since=&cn={cn}", htmx=True)
    assert reload.status == 200  # the Reload button always renders, even for the version held
    box_of(harness).write(m.delete_note, mid)
    deleted = await browser.get(f"/notes/n/{mid}?since=1&cn={cn}", htmx=True)
    assert deleted.status == 200 and "deleted somewhere else" in await deleted.text()
    assert (await browser.get(f"/notes/n/{mid}", htmx=True)).status == 404


async def test_move_goes_to_a_new_address_and_discard_only_removes_an_empty_note(
    make_web: WebFactory,
) -> None:
    harness = await make_web()
    box = box_of(harness)
    recipes = box.write(m.create_notes_folder, "Recipes")
    mid = _mac_note(harness, "Plan", WEEKEND)
    browser = await browser_of(harness)
    moved = await browser.post(
        f"/notes/n/{mid}/move", {"fid": str(recipes.fid), "folder": "all", "q": ""}
    )
    data = await moved.json()
    assert moved.status == 200 and data["url"].startswith("/notes/n/")
    new_mid = int(data["url"].split("/")[3])
    assert new_mid != mid and box.read(m.get_note, mid) is None
    note = box.read(m.get_note, new_mid)
    assert note is not None and note.fid == recipes.fid
    nowhere = await browser.post(f"/notes/n/{new_mid}/move", {"fid": "999999"})
    assert nowhere.status == 404
    kept = await browser.post(f"/notes/n/{new_mid}/discard")
    assert await kept.json() == {"deleted": False} and box.read(m.get_note, new_mid) is not None
    blank = box.write(m.create_note, 0).note.mid
    gone = await browser.post(f"/notes/n/{blank}/discard")
    assert await gone.json() == {"deleted": True} and box.read(m.get_note, blank) is None


async def test_delete_asks_first_then_removes_the_note(make_web: WebFactory) -> None:
    harness = await make_web()
    mid = _mac_note(harness, "Plan", MEETING)
    browser = await browser_of(harness)
    dialog = await browser.get(f"/notes/n/{mid}/delete", htmx=True)
    text = await dialog.text()
    assert dialog.status == 200 and "Delete Note?" in text and "Project sync" in text
    assert (
        await browser.get(f"/notes/n/{mid}/delete")
    ).status == 303  # no script: back to the note
    assert box_of(harness).read(m.get_note, mid) is not None
    done = await browser.post(f"/notes/n/{mid}/delete", {"folder": "all", "q": ""})
    assert done.status == 303 and done.headers["Location"] == "/notes"
    assert box_of(harness).read(m.get_note, mid) is None
    assert (await browser.post(f"/notes/n/{mid}/delete")).status == 404


async def test_folders_are_created_renamed_and_deleted_and_the_default_refuses(
    make_web: WebFactory,
) -> None:
    harness = await make_web()
    box = box_of(harness)
    browser = await browser_of(harness)
    assert "New Folder" in await (await browser.get("/notes/folders/new", htmx=True)).text()
    made = await browser.post("/notes/folders", {"name": "  Travel  "})
    assert made.status == 303
    folders = box.read(lambda s, mb: m.notes_page(s, mb).folders)
    travel = next(f for f in folders if f.name == "Travel")
    assert not travel.is_default and folders[0].is_default and folders[0].name == "Notes"
    taken = await browser.post("/notes/folders", {"name": "travel"}, htmx=True)
    assert taken.status == 422 and "none of your folders" in await taken.text()
    assert (await browser.post("/notes/folders", {"name": "  "}, htmx=True)).status == 422
    renamed = await browser.post(f"/notes/folders/{travel.fid}/rename", {"name": "Trips"})
    assert renamed.status == 303
    assert (await browser.get(f"/notes/folders/{travel.fid}/rename", htmx=True)).status == 200
    default = folders[0]
    assert (await browser.get(f"/notes/folders/{default.fid}/rename", htmx=True)).status == 409
    assert (await browser.post(f"/notes/folders/{default.fid}/rename", {"name": "X"})).status == 409
    assert (await browser.get(f"/notes/folders/{default.fid}/delete", htmx=True)).status == 409
    assert (await browser.post(f"/notes/folders/{default.fid}/delete")).status == 409
    _mac_note(harness, "Boarding", "<html><body>pass</body></html>", travel.fid)
    ask = await (await browser.get(f"/notes/folders/{travel.fid}/delete", htmx=True)).text()
    assert "1 note in it will be deleted" in ask
    gone = await browser.post(f"/notes/folders/{travel.fid}/delete")
    assert gone.status == 303
    assert all(f.fid != travel.fid for f in box.read(lambda s, mb: m.notes_page(s, mb).folders))
    assert not box.read(lambda s, mb: m.notes_page(s, mb).rows)


async def test_every_id_route_gives_another_mailbox_the_same_404(make_web: WebFactory) -> None:
    harness = await make_web()
    mid = _mac_note(harness, "Private", WEEKEND)
    created = box_of(harness).write(m.create_notes_folder, "Mine")
    other = harness.add_user("mallory@example.invalid")
    intruder = harness.browser(other)
    token = await harness.csrf_token(intruder)
    headers = {"Origin": ORIGIN, "X-CSRF-Token": token, "HX-Request": "true"}
    for method, path, args in (
        ("GET", "/notes/n/{}", {"headers": {"HX-Request": "true"}}),
        ("GET", "/notes/n/{}/delete", {"headers": {"HX-Request": "true"}}),
        ("POST", "/notes/n/{}", {"headers": headers, "data": {"cn": "1", "html": "x"}}),
        ("POST", "/notes/n/{}/move", {"headers": headers, "data": {"fid": "0"}}),
        ("POST", "/notes/n/{}/delete", {"headers": headers}),
    ):
        await assert_cross_mailbox_404(
            intruder, path.format(mid), path.format(10**9), method=method, **args
        )
    for method, path, args in (
        ("GET", "/notes/folders/{}/rename", {"headers": {"HX-Request": "true"}}),
        ("GET", "/notes/folders/{}/delete", {"headers": {"HX-Request": "true"}}),
        ("POST", "/notes/folders/{}/rename", {"headers": headers, "data": {"name": "x"}}),
        ("POST", "/notes/folders/{}/delete", {"headers": headers}),
    ):
        await assert_cross_mailbox_404(
            intruder, path.format(created.fid), path.format(10**9), method=method, **args
        )
    assert "Private" not in await (await intruder.get("/notes")).text()
    kept = box_of(harness).read(m.get_note, mid)
    assert kept is not None and kept.title == "Weekend plan"


#: Digits that are not ASCII: ``str.isdigit()`` is true for each, ``int()`` raises for some.
UNICODE_DIGITS = ("\u00b2", "\u0663", "\uff15", "\u2460")
LONG = "9" * 5000


async def test_junk_scopes_ids_and_numbers_are_not_a_server_error(make_web: WebFactory) -> None:
    """``isdigit()`` is true for '²' and ``int('²')`` raises; a 5000-digit number exceeds
    Python's integer-string limit. These answered 500."""
    harness = await make_web()
    for digit in UNICODE_DIGITS:
        for path in ("/notes?folder={}", "/notes/list?folder={}&since=1"):
            response = await harness.client.get(path.format(digit))
            assert response.status < 500, f"{path} {digit!r} -> {response.status}"
    for path in (
        "/notes/n/{}",
        "/notes/n/{}/delete",
        "/notes/folders/{}/rename",
        "/notes/folders/{}/delete",
    ):
        for junk in (*UNICODE_DIGITS, LONG, "-1", "1e3"):
            response = await harness.client.get(path.format(junk), headers={"HX-Request": "true"})
            assert response.status == 404, f"{path} {junk[:8]!r} -> {response.status}"
    mid = _mac_note(harness, "Plan", "<html><body><div>Plan</div></body></html>")
    browser = await browser_of(harness)
    for junk in (*UNICODE_DIGITS, LONG):
        response = await browser.post("/notes/new", {"folder": junk, "q": "x"}, htmx=True)
        assert response.status < 500  # an unknown folder reads as All Notes
        for field in ("cn", "fid"):
            answer = await browser.post(f"/notes/n/{mid}", {field: junk, "html": "<div>x</div>"})
            assert answer.status == 409, answer.status
            answer = await browser.post(f"/notes/n/{mid}/move", {"fid": junk})
            assert answer.status == 404, answer.status
        answer = await harness.client.get(f"/notes/n/{mid}?since={junk}&cn={junk}")
        assert answer.status < 500


async def test_the_editor_sits_inside_its_form_and_new_note_is_a_form_beside_it(
    make_web: WebFactory,
) -> None:
    """The New Note form used to sit in the toolbar, inside the note form. The HTML parser drops
    a form inside a form and the inner end tag closes the outer one, so the editor ended up
    OUTSIDE ``#note-form`` and ``form.querySelector("[data-note-editor]")`` was null: Squire never
    started and no note could be edited. (lxml keeps nested forms, which is how it went unseen.)"""
    harness = await make_web()
    mid = _mac_note(harness, "Plan", "<html><body><div>Plan</div></body></html>")
    browser = await browser_of(harness)
    tree = parse(await (await browser.get(f"/notes/n/{mid}")).text())
    note_form = tree.xpath('//form[@id="note-form"]')[0]
    assert note_form.xpath('.//div[@id="note-editor"][@data-note-editor]')
    assert note_form.xpath(".//*[@data-note-status]")  # the status line is inside it too
    assert not note_form.xpath(".//form") and not note_form.xpath("ancestor::form")
    compose = tree.xpath('//form[@id="compose-note"]')[0]
    assert compose.get("action") == "/notes/new" and compose.get("hidden") is not None
    assert compose.xpath('./input[@name="csrf_token"]') and not compose.xpath("ancestor::form")
    button = note_form.xpath('.//button[@form="compose-note"]')[0]
    assert button.get("type") == "submit" and button.get("aria-label") == "New Note"
    # notes.js starts only "#pane-detail > #note-live > form[data-note-form]": that is where the
    # form is, on a full page and in the fragment htmx swaps into #pane-detail
    assert tree.xpath('//section[@id="pane-detail"]/div[@id="note-live"]/form[@data-note-form]')
    fragment = parse(await (await browser.get(f"/notes/n/{mid}", htmx=True)).text())
    assert fragment.xpath('//div[@id="note-live"]/form[@data-note-form]')
    assert len(tree.xpath("//form[@data-note-form]")) == 1
    # the empty state has its own compose button inside a form of its own
    none = parse(await (await browser.get("/notes")).text())
    assert none.xpath('//div[@class="no-note"]//form[contains(@class,"compose-form")]//button')


async def test_new_note_and_delete_note_inside_an_open_note_do_not_replace_their_targets(
    make_web: WebFactory,
) -> None:
    """``#note-live`` has hx-swap="outerHTML" for its own refresh and (without
    ``hx-disinherit``) passed it down to the New Note form and the Delete Note button inside it.
    Those target ``#pane-detail`` / ``#dialog-slot``, so the swap replaced the TARGET ELEMENT
    ITSELF: the page lost them and note links and dialogs stopped working until a reload."""
    from .test_markup_structure import effective

    harness = await make_web()
    mid = _mac_note(harness, "Plan", "<html><body><div>Plan</div></body></html>")
    browser = await browser_of(harness)
    tree = parse(await (await browser.get(f"/notes/n/{mid}")).text())
    pane = tree.xpath('//div[@id="note-live"]')[0]
    assert pane.get("hx-swap") == "outerHTML" and pane.get("hx-disinherit") == "*"
    new_note = tree.xpath('//form[@id="compose-note"]')[0]
    delete = pane.xpath('.//button[@aria-label="Delete Note"]')[0]
    assert new_note.get("hx-target") == "#pane-detail"
    assert delete.get("hx-target") == "#dialog-slot"
    assert effective(new_note, "hx-swap") is None and effective(delete, "hx-swap") is None
    # what the New Note answer is swapped into #pane-detail's content, not over #pane-detail
    made = await browser.post("/notes/new", {"folder": "all"}, htmx=True)
    assert made.status == 200 and 'id="pane-detail"' not in await made.text()


async def test_the_folder_delete_dialog_counts_the_folders_inside_it_too(
    make_web: WebFactory,
) -> None:
    """The dialog counted only the folder's own notes; the delete takes the whole subtree."""
    from .test_notes_model import _nested

    harness = await make_web()
    box = box_of(harness)
    work = box.write(m.create_notes_folder, "Work")
    inner = _nested(box, work.fid, "Inner")
    _mac_note(harness, "a", "<html><body>a</body></html>", work.fid)
    _mac_note(harness, "b", "<html><body>b</body></html>", inner)
    _mac_note(harness, "c", "<html><body>c</body></html>", inner)
    browser = await browser_of(harness)
    ask = await (await browser.get(f"/notes/folders/{work.fid}/delete", htmx=True)).text()
    assert "1 note in it will be deleted" in ask
    assert "The 1 folder inside it goes with it, with 2 notes." in ask
    plain = await (await browser.get(f"/notes/folders/{inner}/delete", htmx=True)).text()
    assert "2 notes in it will be deleted" in plain and "inside it" not in plain


async def test_a_folder_holding_a_built_in_folder_is_refused_and_a_plain_one_still_goes(
    make_web: WebFactory,
) -> None:
    """Deleting a notes folder took a built-in folder (here Drafts) below it with it."""
    harness = await make_web()
    box = box_of(harness)
    holder = box.write(m.create_notes_folder, "Holder")
    plain = box.write(m.create_notes_folder, "Plain")
    mid = _mac_note(harness, "kept", "<html><body>kept</body></html>", holder.fid)
    with session_scope(harness.factory) as session:
        drafts = session.scalar(select(Folder).where(Folder.special_role == SpecialFolder.DRAFTS))
        assert drafts is not None
        drafts.parent_fid = holder.fid
    browser = await browser_of(harness)
    refused = await browser.post(f"/notes/folders/{holder.fid}/delete")
    assert refused.status == 409
    assert "This folder holds a folder that cannot be deleted." in await refused.text()
    with session_scope(harness.factory) as session:
        assert session.scalar(select(Folder).where(Folder.fid == holder.fid)) is not None
        drafts = session.scalar(select(Folder).where(Folder.special_role == SpecialFolder.DRAFTS))
        assert drafts is not None and drafts.parent_fid == holder.fid
    assert box.read(m.get_note, mid) is not None
    assert (await browser.post(f"/notes/folders/{plain.fid}/delete")).status == 303
    assert all(f.fid != plain.fid for f in box.read(lambda s, mb: m.notes_page(s, mb).folders))
