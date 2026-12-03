"""Contacts model (web/apps/contacts/model.py): what it stores, reads, lists and refuses."""

from __future__ import annotations

import base64
import re
from datetime import date

from sqlalchemy import select

from pyexchangeserver.store import Item, ItemProperty
from pyexchangeserver.web.apps.contacts import model as m

from .conftest import Box

#: A 1x1 PNG.
PNG = base64.b64encode(
    bytes.fromhex(
        "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4"
        "890000000d49444154789c6360000002000001e221bc330000000049454e44ae426082"
    )
).decode()


def _full() -> m.ContactInput:
    return m.ContactInput(
        prefix="Rear Adm.",
        first="Grace",
        middle="Brewster",
        last="Hopper",
        suffix="PhD",
        nickname="Amazing Grace",
        company="US Navy",
        job_title="Rear Admiral",
        department="Computing",
        phones=[("MobilePhone", "+1 555 0112"), ("BusinessPhone", "+1 555 0103")],
        emails=[("EmailAddress1", "grace@navy.example"), ("EmailAddress2", "g@home.example")],
        messaging=[("ImAddress1", "grace@im.example")],
        addresses=[m.AddressInput("Home", "1 Main St", "Arlington", "VA", "22201", "USA")],
        web_page="https://navy.example",
        spouse="Vincent",
        birthday="1906-12-09",
        anniversary="1930-06-15",
        notes="Invented COBOL.\nSecond line.",
    )


def _load(session, mid: int) -> Item:  # noqa: ANN001
    item = session.scalar(select(Item).where(Item.mid == mid))
    assert item is not None
    return item


def _bag(box: Box, mid: int) -> dict[str, str | None]:
    with box.factory() as session:
        item = session.scalar(select(Item).where(Item.mid == mid))
        assert item is not None
        return dict(
            session.execute(
                select(ItemProperty.prop_key, ItemProperty.value_text).where(
                    ItemProperty.item_id == item.id
                )
            )
            .tuples()
            .all()
        )


def test_a_created_contact_reads_back_whole(box: Box) -> None:
    saved = box.write(m.create_contact, _full())
    assert saved.contact is not None
    contact = box.read(m.get_contact, saved.contact.mid)
    assert contact is not None
    assert contact.names.display == "Grace Brewster Hopper PhD"
    assert (contact.names.prefix, contact.names.nickname) == ("Rear Adm.", "Amazing Grace")
    assert [(e.label, e.value) for e in contact.phones] == [
        ("Mobile", "+1 555 0112"),
        ("Work", "+1 555 0103"),
    ]
    assert [e.value for e in contact.emails] == ["grace@navy.example", "g@home.example"]
    assert contact.addresses[0].lines == ("1 Main St", "Arlington VA 22201", "USA")
    assert contact.birthday == date(1906, 12, 9)
    assert contact.anniversary == date(1930, 6, 15)
    assert contact.notes == "Invented COBOL.\nSecond line."
    assert (contact.job_title, contact.department, contact.spouse) == (
        "Rear Admiral",
        "Computing",
        "Vincent",
    )


def test_stored_keys_are_the_eas_ones_and_a_name_gets_no_file_as(box: Box) -> None:
    saved = box.write(m.create_contact, _full())
    bag = _bag(box, saved.contact.mid)
    assert bag["eas:Contacts:FirstName"] == "Grace"
    assert bag["eas:Contacts:Email2Address"] == "g@home.example"
    assert bag["eas:Contacts2:IMAddress"] == "grace@im.example"
    assert bag["eas:Contacts:MobilePhoneNumber"] == "+1 555 0112"
    assert bag["eas:Contacts:HomeAddressPostalCode"] == "22201"
    assert bag["eas:Contacts:Birthday"] == "1906-12-09T00:00:00.000Z"
    # MS-ASCMD R879: FileAs is stored only when the user sets one.
    assert "eas:Contacts:FileAs" not in bag
    assert "ews:contact:FileAsMapping" not in bag


def test_a_photo_is_stored_as_base64_and_served_as_the_image_it_is(box: Box) -> None:
    data = _full()
    data.photo_action, data.photo = "replace", PNG
    saved = box.write(m.create_contact, data)
    assert saved.contact is not None and saved.contact.has_photo
    photo = box.read(m.contact_photo, saved.contact.mid)
    assert photo is not None and photo[1] == "image/png"
    assert photo[0].startswith(b"\x89PNG")
    assert _bag(box, saved.contact.mid)["eas:Contacts:Picture"] == PNG


def test_photo_rules_match_the_eas_guard() -> None:
    assert m.photo_problem("") != ""
    assert m.photo_problem("not base64!!") != ""
    assert m.photo_problem(base64.b64encode(b"plain text, not an image").decode()) != ""
    wrapped = "\n".join(PNG[i : i + 20] for i in range(0, len(PNG), 20))
    assert m.photo_problem(wrapped) == ""  # line-wrapped base64 is normalised
    too_big = base64.b64encode(b"\xff\xd8\xff" + b"\x00" * 60_000).decode()
    assert len(too_big) > m.PICTURE_MAX_BASE64
    assert "too large" in m.photo_problem(too_big)


def test_validation_names_the_field_and_never_raises() -> None:
    bad = m.ContactInput(
        first="x" * 300,
        phones=[("Nope", "1"), ("MobilePhone", "2")],
        emails=[("EmailAddress1", "not an address")],
        birthday="yesterday",
        file_as="Whatever",
        photo_action="sideways",
    )
    errors = m.validate(bad)
    assert {"first", "phones", "emails", "birthday", "file_as", "photo"} <= errors.keys()
    duplicated = m.ContactInput(first="A", phones=[("HomePhone", "1"), ("HomePhone", "2")])
    assert "once" in m.validate(duplicated)["phones"]
    assert m.validate(m.ContactInput()) == {
        "first": "Enter a name, a company or an e-mail address."
    }
    assert m.validate(m.ContactInput(company="Acme")) == {}


def test_a_save_replaces_what_the_form_manages_and_keeps_the_rest(box: Box) -> None:
    saved = box.write(m.create_contact, _full())
    mid = saved.contact.mid
    # Values the form does not manage (an AssistantName from the Mac, a legacy Alias).
    with box.factory.begin() as session:
        item = _load(session, mid)
        item.properties.append(
            ItemProperty(prop_key="eas:Contacts:AssistantName", prop_type=31, value_text="Ada")
        )
        item.properties.append(
            ItemProperty(prop_key="eas:Contacts:Alias", prop_type=31, value_text="old nick")
        )
    edited = m.input_of(box.read(m.get_contact, mid))
    edited.phones = [("MobilePhone", "+1 555 9999")]
    edited.nickname = "Grace"
    edited.birthday = ""
    current = box.read(m.get_contact, mid)
    result = box.write(m.update_contact, mid, current.change_number, edited)
    assert result.contact is not None
    bag = _bag(box, mid)
    assert bag["eas:Contacts:MobilePhoneNumber"] == "+1 555 9999"
    assert "eas:Contacts:BusinessPhoneNumber" not in bag  # dropped from the form: deleted
    assert "eas:Contacts:Birthday" not in bag
    assert bag["eas:Contacts2:NickName"] == "Grace"
    assert "eas:Contacts:Alias" not in bag  # the legacy nickname row goes with a nickname write
    assert bag["eas:Contacts:AssistantName"] == "Ada"  # not the web's to touch
    assert result.contact.change_number > current.change_number


def test_a_stale_form_is_a_conflict_and_a_missing_contact_is_missing(box: Box) -> None:
    saved = box.write(m.create_contact, _full())
    mid, number = saved.contact.mid, saved.contact.change_number
    first = box.write(m.update_contact, mid, number, m.input_of(saved.contact))
    assert first.problem == ""
    stale = box.write(m.update_contact, mid, number, m.input_of(saved.contact))
    assert stale.problem == "conflict"
    assert box.write(m.update_contact, 999_999, 1, m.ContactInput(first="A")).problem == "missing"


def test_file_as_is_stored_only_when_chosen_and_follows_the_names(box: Box) -> None:
    data = _full()
    data.file_as = "LastCommaFirst"
    saved = box.write(m.create_contact, data)
    bag = _bag(box, saved.contact.mid)
    assert bag["ews:contact:FileAsMapping"] == "LastCommaFirst"
    assert bag["eas:Contacts:FileAs"] == "Hopper, Grace Brewster"
    edited = m.input_of(saved.contact)
    assert edited.file_as == "LastCommaFirst"
    edited.first = "Amazing"
    box.write(m.update_contact, saved.contact.mid, saved.contact.change_number, edited)
    assert _bag(box, saved.contact.mid)["eas:Contacts:FileAs"] == "Hopper, Amazing Brewster"
    edited.file_as = m.FILE_AS_AUTO
    current = box.read(m.get_contact, saved.contact.mid)
    box.write(m.update_contact, current.mid, current.change_number, edited)
    bag = _bag(box, saved.contact.mid)
    assert "eas:Contacts:FileAs" not in bag and "ews:contact:FileAsMapping" not in bag


def test_a_file_as_written_by_the_mac_is_kept_on_a_save(box: Box) -> None:
    saved = box.write(m.create_contact, m.ContactInput(first="Grace", last="Hopper"))
    with box.factory.begin() as session:
        item = _load(session, saved.contact.mid)
        item.properties.append(
            ItemProperty(prop_key="eas:Contacts:FileAs", prop_type=31, value_text="Hopper, G.")
        )
        item.change_number += 1
    contact = box.read(m.get_contact, saved.contact.mid)
    form = m.input_of(contact)
    assert form.file_as == m.FILE_AS_KEEP
    form.job_title = "Admiral"
    box.write(m.update_contact, contact.mid, contact.change_number, form)
    assert _bag(box, contact.mid)["eas:Contacts:FileAs"] == "Hopper, G."


def test_the_list_is_sorted_by_surname_and_grouped_by_letter(box: Box) -> None:
    for first, last, company in (
        ("Grace", "Hopper", ""),
        ("Alan", "Turing", ""),
        ("", "", "Acme Ltd"),
        ("Ada", "Lovelace", ""),
        ("Zed", "", ""),
        ("", "", "9 Lives"),
    ):
        box.write(m.create_contact, m.ContactInput(first=first, last=last, company=company))
    rows = box.read(m.list_contacts)
    assert [r.names.display for r in rows] == [
        "9 Lives",
        "Acme Ltd",
        "Grace Hopper",
        "Ada Lovelace",
        "Alan Turing",
        "Zed",
    ]
    sections = m.grouped_by_letter(rows)
    assert [letter for letter, _rows in sections] == ["A", "H", "L", "T", "Z", "#"]
    assert [r.names.display for r in sections[-1][1]] == ["9 Lives"]


def test_search_looks_at_names_emails_company_and_phones_in_sql(box: Box) -> None:
    box.write(m.create_contact, _full())
    box.write(
        m.create_contact,
        m.ContactInput(first="Alan", last="Turing", emails=[("EmailAddress1", "alan@bp.example")]),
    )
    box.write(
        m.create_contact,
        m.ContactInput(first="Ada", last="Lovelace", phones=[("HomePhone", "020 7946 0000")]),
    )

    def found(query: str) -> list[str]:
        return [r.names.last for r in box.read(m.list_contacts, query=query)]

    assert found("hop") == ["Hopper"]
    assert found("grace hopper") == ["Hopper"]  # every word must match
    assert found("grace turing") == []
    assert found("BP.EXAMPLE") == ["Turing"]  # e-mail, case-insensitive
    assert found("navy") == ["Hopper"]  # company
    assert found("7946") == ["Lovelace"]  # phone
    assert found("100%") == []  # LIKE wildcards are escaped
    assert found("") == ["Hopper", "Lovelace", "Turing"]


def test_another_mailbox_never_sees_a_contact(box: Box) -> None:
    saved = box.write(m.create_contact, _full())
    with box.factory() as session:
        assert m.get_contact(session, box.mailbox_id + 1000, saved.contact.mid) is None
        assert m.list_contacts(session, box.mailbox_id + 1000) == ()


def test_delete_leaves_a_tombstone_for_the_phone(box: Box) -> None:
    saved = box.write(m.create_contact, _full())
    assert box.write(m.delete_contact, saved.contact.mid) is True
    assert box.write(m.delete_contact, saved.contact.mid) is False
    assert box.read(m.get_contact, saved.contact.mid) is None


def test_groups_are_names_with_members_stored_as_name_and_address(box: Box) -> None:
    grace = box.write(m.create_contact, _full()).contact
    nameless = box.write(m.create_contact, m.ContactInput(first="No", last="Email")).contact
    group = box.write(m.create_group, "Navy")
    assert box.write(m.create_group, "navy") is None  # names are unique, ignoring case
    assert box.write(m.add_to_group, group.mid, grace.mid) == ""
    assert box.write(m.add_to_group, group.mid, grace.mid) == ""  # twice: still one member
    assert box.write(m.add_to_group, group.mid, nameless.mid) == "no-email"
    assert box.write(m.add_to_group, group.mid, 999_999) == "missing"
    stored = box.read(m.get_group, group.mid)
    assert stored.members == (m.Member("Grace Brewster Hopper PhD", "grace@navy.example"),)
    rows = box.read(m.list_contacts)
    assert [m.in_group(r, stored) for r in rows] == [r.mid == grace.mid for r in rows]
    assert box.write(m.rename_group, group.mid, "  Navy   friends ").name == "Navy friends"
    assert box.write(m.remove_contact_from_group, group.mid, grace.mid) is True
    assert box.read(m.get_group, group.mid).members == ()
    assert box.write(m.delete_group, group.mid) is True
    assert box.read(m.list_groups) == ()


def test_a_group_is_not_a_contact(box: Box) -> None:
    box.write(m.create_group, "Family")
    box.write(m.create_contact, m.ContactInput(first="A", last="B"))
    assert len(box.read(m.list_contacts)) == 1
    assert [g.name for g in box.read(m.list_groups)] == ["Family"]


def test_html_notes_from_the_mac_read_as_text_and_survive_an_unchanged_save(box: Box) -> None:
    saved = box.write(m.create_contact, m.ContactInput(first="A", last="B"))
    with box.factory.begin() as session:
        item = _load(session, saved.contact.mid)
        item.native_body_type, item.body = 2, "<html><body><b>Bold</b> note</body></html>"
        item.change_number += 1
    contact = box.read(m.get_contact, saved.contact.mid)
    assert contact.notes == "Bold note"
    form = m.input_of(contact)
    form.job_title = "Boss"
    box.write(m.update_contact, contact.mid, contact.change_number, form)
    with box.factory() as session:
        item = _load(session, contact.mid)
        assert item.native_body_type == 2 and "<b>Bold</b>" in (item.body or "")


def test_free_slots_offers_only_what_is_unused() -> None:
    used = [("MobilePhone", "1"), ("HomePhone", "2")]
    offered = [slot for slot, _label in m.free_slots(m.PHONE_SLOTS, used)]
    assert "MobilePhone" not in offered and "BusinessPhone" in offered
    assert "MobilePhone" in [slot for slot, _l in m.free_slots(m.PHONE_SLOTS, used, "MobilePhone")]
    every = [(slot, "x") for slot, _l, _k in m.PHONE_SLOTS]
    assert m.free_slots(m.PHONE_SLOTS, every) == []


# ---- audit fixes (C1, C3, C4, C5) --------------------------------------------------------------

#: What XML 1.0 cannot carry (restated here so the test does not trust the code it checks).
_XML_ILLEGAL = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff￾￿]")
_DIRTY = "a\x01b\x0bc\x0cd￾e￿\ud800f"


def _set_props(box: Box, mid: int, props: dict[str, str]) -> None:
    with box.factory() as session, session.begin():
        item = _load(session, mid)
        for key, value in props.items():
            item.properties.append(ItemProperty(prop_key=key, prop_type=0x1F, value_text=value))
        item.change_number += 1


def _everything_stored(box: Box, mid: int) -> list[str]:
    with box.factory() as session:
        item = _load(session, mid)
        texts = [item.subject or "", item.body or ""]
        texts += [p.value_text or "" for p in item.properties]
        return texts


def test_a_control_character_typed_in_any_field_is_never_stored(box: Box) -> None:
    """EWS writes stored text into XML 1.0, which has no spelling for these characters; one
    in a name would make a Mac's whole response ill-formed. TAB, LF and CR stay (the notes)."""
    data = m.ContactInput(
        prefix=_DIRTY,
        first=_DIRTY,
        middle=_DIRTY,
        last=_DIRTY,
        suffix=_DIRTY,
        nickname=_DIRTY,
        company=_DIRTY,
        job_title=_DIRTY,
        department=_DIRTY,
        phones=[("MobilePhone", _DIRTY)],
        emails=[("EmailAddress1", f"a{_DIRTY}@b.example")],
        messaging=[("ImAddress1", _DIRTY)],
        addresses=[m.AddressInput("Home", *([_DIRTY] * 5))],
        web_page=_DIRTY,
        spouse=_DIRTY,
        notes=f"line\x0bone\r\n\ttwo{_DIRTY}",
    )
    saved = box.write(m.create_contact, data)
    assert saved.contact is not None, saved.errors
    mid = saved.contact.mid
    assert not any(_XML_ILLEGAL.search(text) for text in _everything_stored(box, mid))
    assert saved.contact.notes == "lineone\n\ttwoabcdef"
    assert saved.contact.names.first == "abcdef"
    edited = m.input_of(saved.contact)
    edited.job_title = _DIRTY
    edited.notes = f"changed\x00{_DIRTY}"
    done = box.write(m.update_contact, mid, saved.contact.change_number, edited)
    assert done.contact is not None, done.errors
    assert not any(_XML_ILLEGAL.search(text) for text in _everything_stored(box, mid))
    assert box.write(m.create_group, f"Work{_DIRTY}").name == "Workabcdef"


def test_a_web_edit_of_a_phone_number_keeps_the_stored_file_as(box: Box) -> None:
    """A FileAsMapping the form does not offer (DisplayName) must not make the web recompose
    ``""`` and delete the stored FileAs; EWS only ever writes a non-empty composition."""
    made = box.write(m.create_contact, m.ContactInput(first="Ann", last="Lee"))
    mid = made.contact.mid
    _set_props(box, mid, {m.FILE_AS: "Annie (work)", m.FILE_AS_MAPPING_KEY: "DisplayName"})
    contact = box.read(m.get_contact, mid)
    data = m.input_of(contact)
    assert data.file_as == m.FILE_AS_KEEP
    data.phones = [("MobilePhone", "+44 7700 900000")]
    saved = box.write(m.update_contact, mid, contact.change_number, data)
    assert saved.contact is not None, saved.errors
    assert _bag(box, mid).get(m.FILE_AS) == "Annie (work)"
    assert _bag(box, mid).get(m.FILE_AS_MAPPING_KEY) == "DisplayName"
    # a name edit does not rewrite it either: DisplayName has no composition the web knows
    contact = box.read(m.get_contact, mid)
    data = m.input_of(contact)
    data.first = "Anne"
    box.write(m.update_contact, mid, contact.change_number, data)
    assert _bag(box, mid).get(m.FILE_AS) == "Annie (work)"


def test_file_as_is_recomposed_only_when_a_name_part_or_the_choice_changed(box: Box) -> None:
    data = m.ContactInput(first="Ann", last="Lee", file_as="LastCommaFirst")
    made = box.write(m.create_contact, data).contact
    mid = made.mid
    assert _bag(box, mid)[m.FILE_AS] == "Lee, Ann"
    # a FileAs another client stated stays through an edit of something else ...
    with box.factory() as session, session.begin():
        row = next(p for p in _load(session, mid).properties if p.prop_key == m.FILE_AS)
        row.value_text = "Lee, A. (phone)"
    contact = box.read(m.get_contact, mid)
    form = m.input_of(contact)
    assert form.file_as == "LastCommaFirst"
    form.job_title = "Engineer"
    box.write(m.update_contact, mid, contact.change_number, form)
    assert _bag(box, mid)[m.FILE_AS] == "Lee, A. (phone)"
    # ... a name part changed: it follows the mapping again
    contact = box.read(m.get_contact, mid)
    form = m.input_of(contact)
    form.first = "Anne"
    box.write(m.update_contact, mid, contact.change_number, form)
    assert _bag(box, mid)[m.FILE_AS] == "Lee, Anne"
    # ... the choice changed
    contact = box.read(m.get_contact, mid)
    form = m.input_of(contact)
    form.file_as = "FirstSpaceLast"
    box.write(m.update_contact, mid, contact.change_number, form)
    assert _bag(box, mid)[m.FILE_AS] == "Anne Lee"
    assert _bag(box, mid)[m.FILE_AS_MAPPING_KEY] == "FirstSpaceLast"


def test_an_empty_composition_never_deletes_the_stored_file_as(box: Box) -> None:
    made = box.write(
        m.create_contact, m.ContactInput(first="Ann", last="Lee", file_as="LastCommaFirst")
    ).contact
    contact = box.read(m.get_contact, made.mid)
    form = m.input_of(contact)
    form.file_as = "Company"  # the card has no company: that composes ""
    box.write(m.update_contact, made.mid, contact.change_number, form)
    bag = _bag(box, made.mid)
    assert bag[m.FILE_AS] == "Lee, Ann" and bag[m.FILE_AS_MAPPING_KEY] == "Company"


def test_an_untouched_display_name_email_does_not_block_saving(box: Box) -> None:
    """An address another client stored as ``"Name" <addr>`` fails the web's plain regex, so
    no change to the card could be saved until the address was rewritten."""
    made = box.write(m.create_contact, m.ContactInput(first="Ann", last="Lee"))
    mid = made.contact.mid
    _set_props(box, mid, {"eas:Contacts:Email1Address": '"Ann Lee" <ann@lee.example>'})
    contact = box.read(m.get_contact, mid)
    data = m.input_of(contact)
    data.job_title = "Engineer"
    saved = box.write(m.update_contact, mid, contact.change_number, data)
    assert saved.contact is not None, saved.errors
    assert _bag(box, mid)["eas:Contacts:Email1Address"] == '"Ann Lee" <ann@lee.example>'
    assert m.address_of(saved.contact.emails[0].value) == "ann@lee.example"
    # a value the user typed is still judged
    contact = box.read(m.get_contact, mid)
    data = m.input_of(contact)
    data.emails = [("EmailAddress1", "not an address")]
    refused = box.write(m.update_contact, mid, contact.change_number, data)
    assert refused.problem == "errors" and "emails" in refused.errors


def test_the_email_check_accepts_the_display_name_form_and_nothing_loose() -> None:
    for good in ("a@b.example", '"Ann Lee" <a@b.example>', "Ann <a@b.example>", "<a@b.example>"):
        assert m.valid_email(good), good
    for bad in ("", "junk", "a@b@c", "a b@c.d", "Ann <a@b.example>, Bob <c@d.example>", "a@b c"):
        assert not m.valid_email(bad), bad
    assert m.address_of('"Ann Lee" <ann@lee.example>') == "ann@lee.example"
    assert m.address_of("  ann@lee.example ") == "ann@lee.example"
    assert m.address_of("junk") == "junk"


def test_a_display_name_email_is_the_bare_address_in_groups(box: Box) -> None:
    made = box.write(m.create_contact, m.ContactInput(first="Ann", last="Lee")).contact
    _set_props(box, made.mid, {"eas:Contacts:Email1Address": '"Ann Lee" <Ann@Lee.example>'})
    group = box.write(m.create_group, "Friends")
    assert box.write(m.add_to_group, group.mid, made.mid) == ""
    stored = box.read(m.get_group, group.mid)
    assert stored.members == (m.Member("Ann Lee", "Ann@Lee.example"),)
    assert [m.in_group(r, stored) for r in box.read(m.list_contacts)] == [True]
    contact = box.read(m.get_contact, made.mid)
    assert m.groups_of(tuple(e.value for e in contact.emails), (stored,)) == (stored,)
    assert box.write(m.remove_contact_from_group, group.mid, made.mid) is True
    assert box.read(m.get_group, group.mid).members == ()


def test_an_empty_row_on_the_same_label_does_not_wipe_the_address(box: Box) -> None:
    """validate() ignores empty rows when it checks duplicate labels, but the write used to
    put() them in form order, so an empty row on a used label deleted the filled value."""
    data = m.ContactInput(
        first="Ann", emails=[("EmailAddress1", "ann@lee.example"), ("EmailAddress1", "")]
    )
    assert m.validate(data) == {}
    saved = box.write(m.create_contact, data)
    assert saved.contact is not None
    assert [e.value for e in saved.contact.emails] == ["ann@lee.example"]
    # the same for an address block and for the phone table on an update
    both = m.ContactInput(
        first="Ann",
        phones=[("MobilePhone", "1"), ("MobilePhone", " ")],
        addresses=[m.AddressInput("Home", "1 Main St"), m.AddressInput("Home", " ", " ")],
    )
    assert m.validate(both) == {}
    made = box.write(m.create_contact, both).contact
    assert [e.value for e in made.phones] == ["1"]
    assert made.addresses[0].street == "1 Main St"
    again = m.input_of(made)
    again.phones.append(("MobilePhone", ""))
    again.addresses.append(m.AddressInput("Home"))
    kept = box.write(m.update_contact, made.mid, made.change_number, again)
    assert kept.contact is not None, kept.errors
    assert [e.value for e in kept.contact.phones] == ["1"]
    assert kept.contact.addresses[0].street == "1 Main St"
