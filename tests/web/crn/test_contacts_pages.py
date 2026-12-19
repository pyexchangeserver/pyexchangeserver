"""Contacts pages and gestures (handler tests): list, card, edit, save, groups, export."""

from __future__ import annotations

import base64
from dataclasses import replace

import pytest
from sqlalchemy import select as sql_select

from pyexchangeserver.store import Item
from pyexchangeserver.web.apps.contacts import model as m

from ..harness import WebFactory
from ..helpers import (
    assert_clean_markup,
    assert_cross_mailbox_404,
    assert_live_panes_ask_with_since,
    parse,
)
from .test_contacts_model import PNG, _set_props
from .test_markup_structure import nested_forms
from .web_helpers import box_of, browser_of


async def _seed(box) -> dict[str, int]:  # noqa: ANN001
    ids = {}
    for key, first, last, company, email in (
        ("grace", "Grace", "Hopper", "US Navy", "grace@navy.example"),
        ("alan", "Alan", "Turing", "", "alan@bp.example"),
        ("acme", "", "", "Acme Ltd", ""),
    ):
        emails = [("EmailAddress1", email)] if email else []
        saved = box.write(
            m.create_contact, m.ContactInput(first=first, last=last, company=company, emails=emails)
        )
        ids[key] = saved.contact.mid
    return ids


async def test_the_page_is_three_panes_with_lists_letters_and_the_note(
    make_web: WebFactory,
) -> None:
    harness = await make_web()
    ids = await _seed(box_of(harness))
    box_of(harness).write(m.create_group, "Navy")
    tree_text = await (await harness.client.get("/contacts")).text()
    assert_clean_markup(tree_text)
    tree = parse(tree_text)
    assert [e.get("id") for e in tree.xpath('//div[@class="panes"]/*')] == [
        "pane-sidebar",
        "pane-list",
        "pane-detail",
    ]
    side = tree.xpath('//nav[@id="pane-sidebar"]')[0].text_content()
    assert "All Contacts" in side and "Navy" in side
    assert tree.xpath('//nav[@id="pane-sidebar"]//a[@href="/contacts/new"]')
    assert tree.xpath('//a[@href="#pane-sidebar"]') and tree.xpath('//a[@href="#pane-list"]')
    assert "not on the iPhone" in side
    rows = tree.xpath('//a[contains(@class,"contact-row")]')
    assert [r.get("data-mid") for r in rows] == [str(ids[k]) for k in ("acme", "grace", "alan")]
    assert tree.xpath('//li[@class="letter-header"]/text()') == ["A", "H", "T"]
    assert [a.text for a in tree.xpath('//nav[@class="letter-index"]/a')] == ["A", "H", "T"]
    surname = tree.xpath(f'//a[@data-mid="{ids["grace"]}"]//span[@class="surname"]')
    assert [s.text for s in surname] == ["Hopper"]
    assert "No Contact Selected" in tree.xpath('//section[@id="pane-detail"]')[0].text_content()


async def test_search_answers_a_fragment_and_a_live_refresh_a_204_when_nothing_changed(
    make_web: WebFactory,
) -> None:
    harness = await make_web()
    await _seed(box_of(harness))
    browser = await browser_of(harness)
    found = await browser.get("/contacts/list?q=hop", htmx=True)
    text = await found.text()
    assert found.status == 200 and "Hopper" in text and "Turing" not in text
    assert 'hx-swap-oob="innerHTML:#pane-sidebar"' in text  # the Lists sidebar rides along
    assert_live_panes_ask_with_since(text)
    watermark = parse(text).xpath("//*[@data-live-pane]")[0].get("data-watermark")
    same = await browser.get(f"/contacts/list?since={watermark}", htmx=True)
    assert same.status == 204
    box_of(harness).write(m.create_contact, m.ContactInput(first="New", last="One"))
    changed = await browser.get(f"/contacts/list?since={watermark}", htmx=True)
    assert changed.status == 200 and "One" in await changed.text()
    empty = await browser.get("/contacts/list?q=zzzz", htmx=True)
    assert "No Results" in await empty.text()


async def test_a_card_shows_the_fields_with_links_and_is_a_fragment_for_htmx(
    make_web: WebFactory,
) -> None:
    harness = await make_web()
    box = box_of(harness)
    data = m.ContactInput(
        first="Grace",
        last="Hopper",
        company="US Navy",
        job_title="Rear Admiral",
        phones=[("MobilePhone", "+1 555 0112")],
        emails=[("EmailAddress1", "grace@navy.example")],
        addresses=[m.AddressInput("Home", "1 Main St", "Arlington", "VA", "22201", "USA")],
        web_page="navy.example",
        birthday="1906-12-09",
        notes="Invented COBOL.",
        photo_action="replace",
        photo=PNG,
    )
    mid = box.write(m.create_contact, data).contact.mid
    browser = await browser_of(harness)
    fragment = await browser.get(f"/contacts/c/{mid}", htmx=True)
    text = await fragment.text()
    assert "<html" not in text and "Hopper" in text
    tree = parse(text)
    hrefs = [a.get("href") for a in tree.xpath("//a")]
    assert "tel:+15550112" in hrefs
    assert "/mail/compose?to=grace@navy.example" in hrefs
    assert tree.xpath('//div[@class="card-actions"]/a/@href') == [
        "/mail/compose?to=grace@navy.example",
        "tel:+15550112",
    ]
    assert tree.xpath('//div[@class="card-toolbar"]/a[@href="/contacts"]')
    assert any(h and h.startswith("https://maps.apple.com/?q=1%20Main%20St") for h in hrefs)
    assert "https://navy.example" in hrefs  # a bare host gets https://
    assert f"/contacts/c/{mid}/photo" in [i.get("src") for i in tree.xpath("//img")]
    assert "December 9, 1906" in text and "Rear Admiral" in text and "Invented COBOL." in text
    page = await (await browser.get(f"/contacts/c/{mid}")).text()
    assert "<html" in page and 'aria-current="true"' in page  # the row is selected
    assert parse(page).xpath(f'//a[@data-mid="{mid}"]/img[@loading="lazy"]/@src') == [
        f"/contacts/c/{mid}/photo"
    ]
    assert_clean_markup(page)
    photo = await browser.get(f"/contacts/c/{mid}/photo")
    assert photo.status == 200 and photo.headers["Content-Type"] == "image/png"
    assert (await photo.read()).startswith(b"\x89PNG")


async def test_new_contact_starts_with_mobile_and_email_and_keeps_search(
    make_web: WebFactory,
) -> None:
    harness = await make_web()
    browser = await browser_of(harness)
    page = parse(await (await browser.get("/contacts/new?q=hopper")).text())
    edit = page.xpath('//form[@id="contact-form"]')[0]
    assert edit.xpath('.//input[@name="q"]/@value') == ["hopper"]
    assert edit.xpath('.//select[@name="phone_slot"]/option[@selected]/@value') == ["MobilePhone"]
    assert edit.xpath('.//select[@name="email_slot"]/option[@selected]/@value') == ["EmailAddress1"]
    assert edit.xpath('.//input[@name="phone_value"]/@value') == [""]
    assert edit.xpath('.//input[@name="email_value"]/@value') == [""]


async def test_the_edit_form_offers_only_free_slots_and_says_so_when_full(
    make_web: WebFactory,
) -> None:
    harness = await make_web()
    mid = box_of(harness).write(m.create_contact, m.ContactInput(first="A", last="B")).contact.mid
    browser = await browser_of(harness)
    page = parse(await (await browser.get(f"/contacts/c/{mid}/edit", htmx=True)).text())
    assert page.xpath('//form[@id="contact-form"]')
    assert [b.text_content().strip() for b in page.xpath('//div[@class="edit-toolbar"]/*')] == [
        "Cancel",
        "Save",
    ]
    # ⊕ Phone: the new row's label menu offers every free phone slot
    form = {"mid": str(mid), "cn": "1", "first": "A", "last": "B", "op": "add:phone"}
    for _ in range(len(m.PHONE_SLOTS)):
        added = await browser.post("/contacts/edit/form", form, htmx=True)
        tree = parse(await added.text())
        slots = tree.xpath('//select[@name="phone_slot"]')
        form = {**form, "phone_slot": [s.xpath("string(option[@selected]/@value)") for s in slots]}
        form["phone_value"] = ["1"] * len(slots)
        form["op"] = "add:phone"
    assert len(slots) == len(m.PHONE_SLOTS)
    taken = [s.xpath("string(option[@selected]/@value)") for s in slots]
    assert sorted(taken) == sorted(slot for slot, _l, _k in m.PHONE_SLOTS)
    for select in slots:  # each row's menu has only its own label: nothing is free
        assert len(select.xpath("option")) == 1
    assert "in use" in tree.text_content()
    assert tree.xpath('//button[@class="add-row"][@disabled]')


async def test_add_and_remove_rows_and_details_by_op(make_web: WebFactory) -> None:
    harness = await make_web()
    browser = await browser_of(harness)
    base = {"mid": "0", "cn": "0", "first": "A", "last": "B"}
    html = await (
        await browser.post("/contacts/edit/form", {**base, "op": "add:detail:company"}, htmx=True)
    ).text()
    assert parse(html).xpath('//input[@name="company"]') and 'value="company"' in html
    html = await (
        await browser.post(
            "/contacts/edit/form",
            {**base, "show": "company", "company": "X", "op": "remove:company"},
            htmx=True,
        )
    ).text()
    assert not parse(html).xpath('//input[@name="company"]')
    html = await (
        await browser.post(
            "/contacts/edit/form",
            {
                **base,
                "email_slot": ["EmailAddress1", "EmailAddress2"],
                "email_value": ["a@x", "b@x"],
                "op": "remove:email:0",
            },
            htmx=True,
        )
    ).text()
    assert [i.get("value") for i in parse(html).xpath('//input[@name="email_value"]')] == ["b@x"]


async def test_save_creates_and_updates_and_a_stale_form_is_409(make_web: WebFactory) -> None:
    harness = await make_web()
    box = box_of(harness)
    browser = await browser_of(harness)
    created = await browser.post(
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
    text = await created.text()
    assert (
        created.status == 200
        and "Lovelace" in text
        and created.headers["HX-Trigger"] == "contacts-changed"
    )
    mid = box.read(m.list_contacts)[0].mid
    assert created.headers["HX-Push-Url"] == f"/contacts/c/{mid}"
    contact = box.read(m.get_contact, mid)
    edit = {"first": "Ada", "last": "King", "cn": str(contact.change_number), "mid": str(mid)}
    saved = await browser.post(f"/contacts/c/{mid}", edit, htmx=True)
    assert saved.status == 200 and box.read(m.get_contact, mid).names.last == "King"
    stale = await browser.post(f"/contacts/c/{mid}", {**edit, "last": "Other"}, htmx=True)
    assert stale.status == 409 and "changed somewhere else" in await stale.text()
    assert box.read(m.get_contact, mid).names.last == "King"
    invalid = await browser.post(
        f"/contacts/c/{mid}", {"cn": str(box.read(m.get_contact, mid).change_number)}, htmx=True
    )
    assert invalid.status == 422 and "Enter a name" in await invalid.text()
    plain = await browser.post(
        f"/contacts/c/{mid}", {**edit, "cn": str(box.read(m.get_contact, mid).change_number)}
    )
    assert plain.status == 303 and plain.headers["Location"] == f"/contacts/c/{mid}"


async def test_a_photo_over_48kb_or_not_an_image_is_refused(make_web: WebFactory) -> None:
    harness = await make_web()
    browser = await browser_of(harness)
    big = base64.b64encode(b"\xff\xd8\xff" + b"\0" * 60_000).decode()
    for photo in (big, base64.b64encode(b"text").decode(), "###"):
        refused = await browser.post(
            "/contacts/new",
            {"first": "A", "last": "B", "photo_action": "replace", "photo": photo, "cn": "0"},
            htmx=True,
        )
        assert refused.status == 422
    assert box_of(harness).read(m.list_contacts) == ()
    ok = await browser.post(
        "/contacts/new",
        {"first": "A", "last": "B", "photo_action": "replace", "photo": PNG, "cn": "0"},
        htmx=True,
    )
    assert ok.status == 200 and box_of(harness).read(m.list_contacts)[0].has_photo


async def test_delete_asks_first_and_removes_one_or_many(make_web: WebFactory) -> None:
    harness = await make_web()
    ids = await _seed(box_of(harness))
    browser = await browser_of(harness)
    dialog = await browser.get(f"/contacts/c/{ids['alan']}/delete", htmx=True)
    assert "Delete Contact?" in await dialog.text()
    gone = await browser.post(f"/contacts/c/{ids['alan']}/delete")
    assert gone.status == 303
    assert (await browser.post(f"/contacts/c/{ids['alan']}/delete")).status == 404
    many = await browser.post(
        "/contacts/delete", [("mid", str(ids["grace"])), ("mid", str(ids["acme"])), ("mid", "x")]
    )
    assert many.status == 303 and box_of(harness).read(m.list_contacts) == ()


async def test_groups_create_rename_add_remove_delete(make_web: WebFactory) -> None:
    harness = await make_web()
    ids = await _seed(box_of(harness))
    box = box_of(harness)
    browser = await browser_of(harness)
    dialog = await (await browser.get("/contacts/groups/new", htmx=True)).text()
    assert 'name="name"' in dialog
    created = await browser.post("/contacts/groups", {"name": "Navy"}, htmx=True)
    gid = box.read(m.list_groups)[0].mid
    assert created.status == 204 and created.headers["HX-Redirect"] == f"/contacts?list={gid}"
    duplicate = await browser.post("/contacts/groups", {"name": "navy"}, htmx=True)
    assert duplicate.status == 422 and "none of your lists" in await duplicate.text()
    added = await browser.post(f"/contacts/groups/{gid}/add", {"mid": str(ids["grace"])}, htmx=True)
    assert added.status == 200 and "Navy" in await added.text()
    refused = await browser.post(
        f"/contacts/groups/{gid}/add", {"mid": str(ids["acme"])}, htmx=True
    )
    assert "Add an e-mail address first" in await refused.text()
    in_list = parse(await (await browser.get(f"/contacts?list={gid}")).text())
    assert [r.get("data-mid") for r in in_list.xpath('//a[contains(@class,"contact-row")]')] == [
        str(ids["grace"])
    ]
    assert (await browser.post(f"/contacts/groups/{gid}/rename", {"name": "Fleet"})).status == 303
    assert box.read(m.get_group, gid).name == "Fleet"
    await browser.post(
        f"/contacts/groups/{gid}/remove-contact", {"mid": str(ids["grace"])}, htmx=True
    )
    assert box.read(m.get_group, gid).members == ()
    assert (await browser.post(f"/contacts/groups/{gid}/delete")).status == 303
    assert box.read(m.list_groups) == ()
    assert (await browser.post(f"/contacts/groups/{gid}/delete")).status == 404


async def test_vcard_export_of_one_a_group_and_all(make_web: WebFactory) -> None:
    harness = await make_web()
    ids = await _seed(box_of(harness))
    box = box_of(harness)
    gid = box.write(m.create_group, "Navy").mid
    box.write(m.add_to_group, gid, ids["grace"])
    browser = await browser_of(harness)
    one = await browser.get(f"/contacts/c/{ids['grace']}/vcard")
    body = await one.text()
    assert one.headers["Content-Type"].startswith("text/vcard")
    assert 'filename="Grace-Hopper.vcf"' in one.headers["Content-Disposition"]
    assert body.startswith("BEGIN:VCARD\r\nVERSION:3.0\r\n") and "FN:Grace Hopper" in body
    assert "EMAIL;TYPE=INTERNET:grace@navy.example" in body and body.count("BEGIN:VCARD") == 1
    group = await (await browser.get(f"/contacts/groups/{gid}/vcard")).text()
    assert group.count("BEGIN:VCARD") == 1 and "Hopper" in group
    everything = await (await browser.get("/contacts/vcard")).text()
    assert everything.count("BEGIN:VCARD") == 3
    selected = await (await browser.get(f"/contacts/vcard?mid={ids['alan']}&mid=bad")).text()
    assert selected.count("BEGIN:VCARD") == 1 and "Turing" in selected


def test_a_lone_carriage_return_in_a_vcard_value_does_not_end_the_line() -> None:
    """``\\r\\n`` was turned into ``\\n`` but a lone CR was written as it was, which a reader
    takes for the end of the content line (the rest of the note then parses as a property)."""
    from pyexchangeserver.web.apps.contacts.vcard import vcard_of

    item = Item(mid=1, change_number=1, body=None, native_body_type=None)
    contact = m.contact_of(
        item,
        {m.FIRST_NAME: "Ann", m.LAST_NAME: "Lee", "eas:Contacts:Email1Address": "a@b.example"},
    )
    note = "one\rBEGIN:VCARD\r\ntwo\nthree"
    card = vcard_of(m.ExportedContact(replace(contact, notes=note), "", ""))
    assert "NOTE:one\\nBEGIN:VCARD\\ntwo\\nthree\r\n" in card
    assert "\r" not in card.replace("\r\n", "")  # every CR is half of a line ending


async def test_the_card_links_a_display_name_email_by_its_bare_address(
    make_web: WebFactory,
) -> None:
    harness = await make_web()
    box = box_of(harness)
    mid = box.write(m.create_contact, m.ContactInput(first="Ann", last="Lee")).contact.mid
    _set_props(box, mid, {"eas:Contacts:Email1Address": '"Ann Lee" <ann@lee.example>'})
    browser = await browser_of(harness)
    tree = parse(await (await browser.get(f"/contacts/c/{mid}")).text())
    links = [a.get("href") for a in tree.xpath('//li[@class="card-field"]//a')]
    assert links == ["/mail/compose?to=ann@lee.example"]
    vcard = await (await browser.get(f"/contacts/c/{mid}/vcard")).text()
    assert "EMAIL;TYPE=INTERNET:ann@lee.example\r\n" in vcard


async def test_another_mailbox_gets_the_same_404_for_every_id_route(make_web: WebFactory) -> None:
    harness = await make_web()
    ids = await _seed(box_of(harness))
    box_of(harness).write(m.create_group, "Navy")
    gid = box_of(harness).read(m.list_groups)[0].mid
    other = harness.add_user("mallory@example.invalid")
    intruder = harness.browser(other)
    token = await harness.csrf_token(intruder)
    from ..harness import ORIGIN

    headers = {"Origin": ORIGIN, "X-CSRF-Token": token}
    mid = ids["grace"]
    for method, path, args in (
        ("GET", "/contacts/c/{}", {}),
        ("GET", "/contacts/c/{}/edit", {}),
        ("GET", "/contacts/c/{}/photo", {}),
        ("GET", "/contacts/c/{}/vcard", {}),
        ("GET", "/contacts/c/{}/delete", {}),
        ("POST", "/contacts/c/{}", {"headers": headers, "data": {"first": "x", "cn": "1"}}),
        ("POST", "/contacts/c/{}/delete", {"headers": headers}),
    ):
        await assert_cross_mailbox_404(
            intruder, path.format(mid), path.format(10**9), method=method, **args
        )
    for method, path, args in (
        ("GET", "/contacts/groups/{}/vcard", {}),
        ("GET", "/contacts/groups/{}/rename", {}),
        ("POST", "/contacts/groups/{}/delete", {"headers": headers}),
        ("POST", "/contacts/groups/{}/rename", {"headers": headers, "data": {"name": "x"}}),
    ):
        await assert_cross_mailbox_404(
            intruder, path.format(gid), path.format(10**9), method=method, **args
        )
    # the intruder's own list is empty and nothing of alice's was changed
    assert "Hopper" not in await (await intruder.get("/contacts")).text()
    assert len(box_of(harness).read(m.list_contacts)) == 3


async def test_a_list_row_keeps_the_space_between_first_name_and_bold_surname(
    make_web: WebFactory,
) -> None:
    """The row is a flex box, which drops a space that sits between a text node and an element
    directly inside it; the name is therefore one inline wrapper (``.contact-name``)."""
    harness = await make_web()
    ids = await _seed(box_of(harness))
    tree = parse(await (await harness.client.get("/contacts")).text())
    row = tree.xpath(f'//a[@data-mid="{ids["grace"]}"]')[0]
    assert not row.text and all(not child.tail for child in row)  # no bare text in the flex row
    assert row.xpath('./span[@aria-hidden="true"]')[0].text == "GH"
    name = row.xpath('./span[@class="contact-summary"]/span[@class="contact-name"]')[0]
    assert name.text_content() == "Grace Hopper"
    assert row.xpath('.//span[@class="surname"]')[0].text == "Hopper"


#: Digits that are not ASCII: ``str.isdigit()`` is true for each, ``int()`` raises for some.
UNICODE_DIGITS = ("\u00b2", "\u0663", "\uff15", "\u2460")
LONG = "9" * 5000


async def test_junk_scopes_ids_and_numbers_are_not_a_server_error(make_web: WebFactory) -> None:
    """``isdigit()`` is true for '²' and ``int('²')`` raises; a 5000-digit number exceeds
    Python's integer-string limit. These answered 500."""
    harness = await make_web()
    box_of(harness).write(m.create_contact, m.ContactInput(first="Ann", last="Lee"))
    for digit in UNICODE_DIGITS:
        for path in (
            "/contacts?list={}",
            "/contacts/list?list={}&since=1",
            "/contacts/vcard?mid={}",
        ):
            response = await harness.client.get(path.format(digit))
            assert response.status < 500, f"{path} {digit!r} -> {response.status}"
    for path in (
        "/contacts/c/{}",
        "/contacts/c/{}/edit",
        "/contacts/c/{}/photo",
        "/contacts/c/{}/vcard",
        "/contacts/groups/{}/rename",
        "/contacts/groups/{}/vcard",
    ):
        for junk in (*UNICODE_DIGITS, LONG, "-1", "1e3"):
            response = await harness.client.get(path.format(junk), headers={"HX-Request": "true"})
            assert response.status == 404, f"{path} {junk[:8]!r} -> {response.status}"
    browser = await browser_of(harness)
    for junk in (*UNICODE_DIGITS, LONG):
        for path, data in (
            ("/contacts/edit/form", {"mid": junk, "cn": junk, "op": "add:phone", "list": junk}),
            ("/contacts/edit/form", {"mid": "1", "op": f"remove:phone:{junk}"}),
            ("/contacts/new", {"first": "Zed", "cn": junk, "list": junk}),
            ("/contacts/delete", {"mid": junk}),
        ):
            response = await browser.post(path, data, htmx=True)
            assert response.status < 500, f"{path} {junk[:8]!r} -> {response.status}"


async def test_the_selection_export_does_not_put_the_csrf_token_in_the_url(
    make_web: WebFactory,
) -> None:
    """The selection form carries the hidden csrf_token and its "Export vCard" button
    used formmethod=get, so GET /contacts/vcard?csrf_token=<session token> went into the browser
    history and the proxy's access log. The export is a GET form of its own, without a token."""
    harness = await make_web()
    ids = await _seed(box_of(harness))
    tree = parse(await (await harness.client.get("/contacts")).text())
    selection = tree.xpath('//form[@id="contacts-selection"]')[0]
    assert selection.get("method") == "post" and selection.xpath('.//input[@name="csrf_token"]')
    assert not selection.xpath(".//*[@formmethod]") and not selection.xpath(".//*[@formaction]")
    export = tree.xpath('//form[@id="contacts-export"]')[0]
    assert export.get("method") == "get" and export.get("action") == "/contacts/vcard"
    assert not export.xpath('.//input[@name="csrf_token"]') and not export.xpath(".//input")
    button = selection.xpath('.//button[@form="contacts-export"]')[0]
    assert button.get("type") == "submit" and button.text_content() == "Export vCard"
    # no GET form of the page carries the token
    for get_form in tree.xpath('//form[translate(@method,"GET","get")="get"]'):
        assert not get_form.xpath('.//input[@name="csrf_token"]'), get_form.get("id")
    # and the file the export asks for needs no token
    browser = await browser_of(harness)
    answer = await browser.get(f"/contacts/vcard?mid={ids['alan']}")
    assert answer.status == 200 and (await answer.text()).count("BEGIN:VCARD") == 1


async def test_deleting_the_selection_asks_first_and_names_how_many(
    make_web: WebFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ "Select All Contacts" then Delete hard-deleted up to 500 contacts, on every device,
    with no question. The Delete button now asks the server for a dialog naming the count."""
    harness = await make_web()
    box = box_of(harness)
    ids = await _seed(box)
    tree = parse(await (await harness.client.get("/contacts")).text())
    delete = tree.xpath(
        '//form[@id="contacts-selection"]//button[contains(@class,"button-danger")]'
    )
    assert delete[0].get("type") == "button"  # it no longer submits the selection by itself
    assert delete[0].get("hx-post") == "/contacts/delete/confirm"
    assert delete[0].get("hx-target") == "#dialog-slot"
    browser = await browser_of(harness)
    chosen = [("mid", str(ids["grace"])), ("mid", str(ids["alan"])), ("mid", "999999")]
    answer = await browser.post("/contacts/delete/confirm", chosen, htmx=True)
    dialog = parse(await answer.text())
    assert answer.status == 200
    assert dialog.xpath("string(//h2)") == "Delete 2 Contacts?"  # the one nobody has is not counted
    assert "2 contacts are deleted on the iPhone and the Mac too" in dialog.text_content()
    form = dialog.xpath('//form[contains(@class,"dialog-card")]')[0]
    assert form.get("action") == "/contacts/delete" and form.get("method") == "post"
    mids = form.xpath("string(.//input[@name='mids']/@value)")
    assert mids == f"{ids['grace']},{ids['alan']}"
    assert len(box.read(m.list_contacts)) == 3  # asking deleted nothing
    # nothing selected, or nothing left: no dialog
    assert (
        await browser.post("/contacts/delete/confirm", {"mid": "999999"}, htmx=True)
    ).status == 204
    assert (await browser.post("/contacts/delete/confirm", {}, htmx=True)).status == 204
    # confirming posts the ids the dialog carried
    done = await browser.post("/contacts/delete", {"mids": mids})
    assert done.status == 303 and done.headers["Location"] == "/contacts"
    assert [r.names.display for r in box.read(m.list_contacts)] == ["Acme Ltd"]
    # at most MOST_AT_ONCE go at a time, and the dialog says so
    from pyexchangeserver.web.apps.contacts import routes

    for index in range(4):
        box.write(m.create_contact, m.ContactInput(first=f"Pat{index}", last="Lee"))
    monkeypatch.setattr(routes, "MOST_AT_ONCE", 2)
    every = [("mid", str(r.mid)) for r in box.read(m.list_contacts)]
    answer = await browser.post("/contacts/delete/confirm", every, htmx=True)
    text = await answer.text()
    assert "Delete 2 Contacts?" in text and "The other 3 selected stay" in text
    await browser.post("/contacts/delete", every)
    assert len(box.read(m.list_contacts)) == 3


async def test_a_group_member_who_is_no_contact_can_be_removed_without_a_nested_form(
    make_web: WebFactory,
) -> None:
    """The remove button of a "Not in your contacts" row sat in a form inside the selection form.
    The HTML parser drops the inner form tag and its end tag closes the OUTER form, so the button
    submitted the selection form (to /contacts/delete) and the rows after it left the form."""
    harness = await make_web()
    box = box_of(harness)
    ids = await _seed(box)
    group = box.write(m.create_group, "Navy")
    box.write(m.add_to_group, group.mid, ids["grace"])
    with box.factory() as session, session.begin():
        item = session.scalar(sql_select(Item).where(Item.mid == group.mid))
        assert item is not None
        row = next(p for p in item.properties if p.prop_key == m.DLIST_MEMBERS_KEY)
        row.value_text = (
            '[{"Name":"Grace","EmailAddress":"grace@navy.example"},'
            '{"Name":"Out Sider","EmailAddress":"outsider@else.example"}]'
        )
        item.change_number += 1
    text = await (await harness.client.get(f"/contacts?list={group.mid}")).text()
    assert not nested_forms(text)
    tree = parse(text)
    row = tree.xpath('//li[contains(@class,"contact-external")]')[0]
    button = row.xpath(".//button")[0]
    assert button.get("form") == "remove-member-0" and not row.xpath(".//form")
    remove = tree.xpath('//form[@id="remove-member-0"]')[0]
    assert remove.get("action") == f"/contacts/groups/{group.mid}/remove"
    assert remove.xpath("string(input[@name='address']/@value)") == "outsider@else.example"
    assert remove.xpath("string(input[@name='csrf_token']/@value)")
    assert not remove.xpath("ancestor::form")
    browser = await browser_of(harness)
    answer = await browser.post(
        f"/contacts/groups/{group.mid}/remove", {"address": "outsider@else.example"}
    )
    assert answer.status == 303
    assert [member.email for member in box.read(m.get_group, group.mid).members] == [
        "grace@navy.example"
    ]
